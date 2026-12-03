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

pub fn open_pty(cols: u16, rows: u16) -> io::Result<PtyPair> {
    let master_raw = unsafe { libc::posix_openpt(libc::O_RDWR | libc::O_NOCTTY) };
    if master_raw < 0 {
        return Err(io::Error::last_os_error());
    }
    let master_owned = unsafe { OwnedFd::from_raw_fd(master_raw) };
    set_cloexec(master_owned.as_raw_fd())?;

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

    let slave_raw = unsafe { libc::open(slave_path.as_ptr(), libc::O_RDWR | libc::O_NOCTTY) };
    if slave_raw < 0 {
        return Err(io::Error::last_os_error());
    }
    let slave_owned = unsafe { OwnedFd::from_raw_fd(slave_raw) };
    set_cloexec(slave_owned.as_raw_fd())?;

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
    let d1 = unsafe { libc::dup(slave.as_raw_fd()) };
    if d1 < 0 {
        return Err(io::Error::last_os_error());
    }
    let d2 = unsafe { libc::dup(slave.as_raw_fd()) };
    if d2 < 0 {
        unsafe { libc::close(d1) };
        return Err(io::Error::last_os_error());
    }
    let d3 = unsafe { libc::dup(slave.as_raw_fd()) };
    if d3 < 0 {
        unsafe {
            libc::close(d1);
            libc::close(d2);
        }
        return Err(io::Error::last_os_error());
    }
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
