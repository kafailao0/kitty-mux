//! Cross-platform POSIX PTY allocation (`posix_openpt` + `grantpt` + `unlockpt` + `ptsname`)
//! wrapped in `tokio::io::unix::AsyncFd` for zero-thread-per-pane epoll/kqueue multiplexing.

use std::ffi::CStr;
use std::io;
use std::os::unix::io::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::process::Stdio;
use std::sync::Mutex;
use tokio::io::unix::AsyncFd;

static PTSNAME_LOCK: Mutex<()> = Mutex::new(());

pub struct PtyPair {
    pub master: AsyncFd<OwnedFd>,
    pub slave: OwnedFd,
}

fn set_cloexec(fd: RawFd) -> io::Result<()> {
    unsafe {
        let flags = libc::fcntl(fd, libc::F_GETFD);
        if flags < 0 {
            return Err(io::Error::last_os_error());
        }
        if libc::fcntl(fd, libc::F_SETFD, flags | libc::FD_CLOEXEC) < 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

fn set_nonblocking(fd: RawFd) -> io::Result<()> {
    unsafe {
        let flags = libc::fcntl(fd, libc::F_GETFL);
        if flags < 0 {
            return Err(io::Error::last_os_error());
        }
        if libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) < 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

pub fn set_pty_size(fd: RawFd, cols: u16, rows: u16) -> io::Result<()> {
    let ws = libc::winsize {
        ws_row: if rows == 0 { 24 } else { rows },
        ws_col: if cols == 0 { 80 } else { cols },
        ws_xpixel: 0,
        ws_ypixel: 0,
    };
    let rc = unsafe { libc::ioctl(fd, libc::TIOCSWINSZ as _, &ws) };
    if rc < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn dup_cloexec(fd: RawFd) -> io::Result<RawFd> {
    // Min fd=3 ensures the duplicated fd never aliases 0/1/2 so std::process::Command's
    // dup2(d, 0/1/2) always clears FD_CLOEXEC on stdio while exec closes the original dup.
    let duped = unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 3) };
    if duped < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(duped)
}

pub fn open_pty(cols: u16, rows: u16) -> io::Result<PtyPair> {
    let mut master_raw =
        unsafe { libc::posix_openpt(libc::O_RDWR | libc::O_NOCTTY | libc::O_CLOEXEC) };
    let need_master_cloexec = if master_raw < 0 {
        let err = io::Error::last_os_error();
        if err.raw_os_error() == Some(libc::EINVAL) {
            // macOS posix_openpt rejects O_CLOEXEC; fall back to immediate fcntl(FD_CLOEXEC).
            master_raw = unsafe { libc::posix_openpt(libc::O_RDWR | libc::O_NOCTTY) };
            if master_raw < 0 {
                return Err(io::Error::last_os_error());
            }
            true
        } else {
            return Err(err);
        }
    } else {
        false
    };
    let master_owned = unsafe { OwnedFd::from_raw_fd(master_raw) };
    if need_master_cloexec {
        set_cloexec(master_owned.as_raw_fd())?;
    }

    if unsafe { libc::grantpt(master_owned.as_raw_fd()) } < 0 {
        return Err(io::Error::last_os_error());
    }
    if unsafe { libc::unlockpt(master_owned.as_raw_fd()) } < 0 {
        return Err(io::Error::last_os_error());
    }

    let slave_path = {
        let _guard = PTSNAME_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let ptr = unsafe { libc::ptsname(master_owned.as_raw_fd()) };
        if ptr.is_null() {
            return Err(io::Error::last_os_error());
        }
        unsafe { CStr::from_ptr(ptr) }.to_owned()
    };

    let slave_raw = unsafe {
        libc::open(
            slave_path.as_ptr(),
            libc::O_RDWR | libc::O_NOCTTY | libc::O_CLOEXEC,
        )
    };
    if slave_raw < 0 {
        return Err(io::Error::last_os_error());
    }
    let slave_owned = unsafe { OwnedFd::from_raw_fd(slave_raw) };

    let _ = set_pty_size(master_owned.as_raw_fd(), cols, rows);
    set_nonblocking(master_owned.as_raw_fd())?;

    // SAFETY: `master_owned` is a valid open PTY master fd exclusively owned by `AsyncFd`
    // and remains open for the entire lifetime of `AsyncFd`.
    let master_async = unsafe { AsyncFd::register(master_owned) }?;
    Ok(PtyPair {
        master: master_async,
        slave: slave_owned,
    })
}

pub fn dup_slave_stdio(slave: &OwnedFd) -> io::Result<(Stdio, Stdio, Stdio)> {
    let raw = slave.as_raw_fd();
    let d1 = dup_cloexec(raw)?;
    let d2 = match dup_cloexec(raw) {
        Ok(fd) => fd,
        Err(e) => {
            unsafe { libc::close(d1) };
            return Err(e);
        }
    };
    let d3 = match dup_cloexec(raw) {
        Ok(fd) => fd,
        Err(e) => {
            unsafe {
                libc::close(d1);
                libc::close(d2);
            }
            return Err(e);
        }
    };
    unsafe {
        Ok((
            Stdio::from_raw_fd(d1),
            Stdio::from_raw_fd(d2),
            Stdio::from_raw_fd(d3),
        ))
    }
}

pub async fn pty_read(master: &AsyncFd<OwnedFd>, buf: &mut [u8]) -> io::Result<usize> {
    loop {
        let mut guard = master.readable().await?;
        match guard.try_io(|inner| {
            let n = unsafe {
                libc::read(
                    inner.as_raw_fd(),
                    buf.as_mut_ptr() as *mut libc::c_void,
                    buf.len(),
                )
            };
            if n < 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(n as usize)
            }
        }) {
            Ok(res) => return res,
            Err(_would_block) => continue,
        }
    }
}

pub async fn pty_write_all(master: &AsyncFd<OwnedFd>, mut data: &[u8]) -> io::Result<()> {
    while !data.is_empty() {
        let mut guard = master.writable().await?;
        match guard.try_io(|inner| {
            let n = unsafe {
                libc::write(
                    inner.as_raw_fd(),
                    data.as_ptr() as *const libc::c_void,
                    data.len(),
                )
            };
            if n < 0 {
                Err(io::Error::last_os_error())
            } else if n == 0 {
                Err(io::Error::new(io::ErrorKind::WriteZero, "PTY write zero"))
            } else {
                Ok(n as usize)
            }
        }) {
            Ok(Ok(n)) => data = &data[n..],
            Ok(Err(e)) => return Err(e),
            Err(_would_block) => continue,
        }
    }
    Ok(())
}

/// Non-blocking `poll(POLLIN, 0)` check: returns `true` when the PTY master currently has unread
/// bytes queued from the child (`zmx attach`), indicating active backpressure when credits <= 0.
pub fn pty_has_readable_data(fd: RawFd) -> bool {
    let mut pfd = libc::pollfd {
        fd,
        events: libc::POLLIN,
        revents: 0,
    };
    let rc = unsafe { libc::poll(&mut pfd, 1, 0) };
    rc > 0 && (pfd.revents & libc::POLLIN) != 0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn has_cloexec(fd: RawFd) -> bool {
        let flags = unsafe { libc::fcntl(fd, libc::F_GETFD) };
        flags >= 0 && (flags & libc::FD_CLOEXEC) != 0
    }

    #[tokio::test]
    async fn pty_and_dup_slave_stdio_set_cloexec_and_do_not_leak_to_children() {
        let pair1 = open_pty(80, 24).expect("open_pty 1");
        let pair2 = open_pty(80, 24).expect("open_pty 2");
        assert!(has_cloexec(pair1.master.as_raw_fd()));
        assert!(has_cloexec(pair1.slave.as_raw_fd()));
        assert!(has_cloexec(pair2.master.as_raw_fd()));
        assert!(has_cloexec(pair2.slave.as_raw_fd()));

        // Verify dup_cloexec produces fds >= 3 with FD_CLOEXEC set.
        let d_check = dup_cloexec(pair1.slave.as_raw_fd()).expect("dup_cloexec");
        assert!(d_check >= 3);
        assert!(has_cloexec(d_check));
        unsafe { libc::close(d_check) };

        // Hold pair2's dup_slave_stdio fds open concurrently while spawning a child on pair1.
        let _p2_stdio = dup_slave_stdio(&pair2.slave).expect("dup_slave_stdio 2");
        let (p1_i, p1_o, p1_e) = dup_slave_stdio(&pair1.slave).expect("dup_slave_stdio 1");

        // Verify the child inherits ZERO extra PTY slave/master FDs (>= 3), including both
        // pair2's concurrently-open dup_slave_stdio FDs and pair1's own pre-dup2 stdio FDs.
        let script = r#"
leaked=0
if [ -d /proc/self/fd ]; then
  for p in /proc/self/fd/*; do
    fd="${p##*/}"
    [ "$fd" -ge 3 ] 2>/dev/null || continue
    target="$(readlink "$p" 2>/dev/null || true)"
    case "$target" in
      *pts/*|*ptmx*|*ttys*) leaked=$((leaked + 1)) ;;
    esac
  done
else
  for fd in $(seq 3 128); do
    if (exec >&$fd) 2>/dev/null; then
      leaked=$((leaked + 1))
    fi
  done
fi
echo "LEAKED=$leaked"
"#;
        let mut child = tokio::process::Command::new("/bin/sh")
            .args(["-c", script])
            .stdin(p1_i)
            .stdout(p1_o)
            .stderr(p1_e)
            .spawn()
            .expect("spawn child");
        drop(pair1.slave);

        let mut buf = [0u8; 256];
        let mut out = Vec::new();
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(3);
        while tokio::time::Instant::now() < deadline {
            match tokio::time::timeout(
                std::time::Duration::from_millis(500),
                pty_read(&pair1.master, &mut buf),
            )
            .await
            {
                Ok(Ok(0)) | Ok(Err(_)) => break,
                Ok(Ok(n)) => {
                    out.extend_from_slice(&buf[..n]);
                    if String::from_utf8_lossy(&out).contains("LEAKED=") {
                        break;
                    }
                }
                Err(_) => break,
            }
        }
        let status = child.wait().await.expect("child wait");
        assert!(status.success(), "child status={status:?}");
        let txt = String::from_utf8_lossy(&out);
        assert!(txt.contains("LEAKED=0"), "child inherited leaked PTY FDs: {txt:?}");
    }
}
