"""Run Windows child processes in a kill-on-close Job, with real deadlines."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time

from command_runtime import checkpoint, remaining_timeout


def run_process(argv: list[str], timeout: float = 30.0, check: bool = False) -> subprocess.CompletedProcess:
    """Contain descendants before they can start; avoid inherited PIPE deadlocks."""
    deadline = time.perf_counter() + remaining_timeout(timeout)
    job = process = thread = None
    # Temporary files avoid communicate() waiting for inherited pipe handles.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            checkpoint()
            if os.name == "nt":
                import msvcrt
                import win32api
                import win32con
                import win32job
                import win32process

                job = win32job.CreateJobObject(None, "")
                info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
                info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
                # Inheritable duplicates provide the suspended child's standard I/O.
                handles = []
                with open(os.devnull, "rb") as stdin:
                    try:
                        for file in (stdin, stdout, stderr):
                            handles.append(win32api.DuplicateHandle(
                                win32api.GetCurrentProcess(), msvcrt.get_osfhandle(file.fileno()),
                                win32api.GetCurrentProcess(), 0, True, win32con.DUPLICATE_SAME_ACCESS,
                            ))
                        startup = win32process.STARTUPINFO()
                        startup.dwFlags = win32process.STARTF_USESTDHANDLES
                        startup.hStdInput, startup.hStdOutput, startup.hStdError = handles
                        process, thread, _, _ = win32process.CreateProcess(
                            None, subprocess.list2cmdline(argv), None, None, True,
                            win32con.CREATE_SUSPENDED | win32con.CREATE_NO_WINDOW,
                            None, None, startup,
                        )
                        # Fail closed if containment is unavailable: never start the command.
                        win32job.AssignProcessToJobObject(job, process)
                        win32process.ResumeThread(thread)
                    finally:
                        for handle in handles:
                            handle.Close()
                import win32event
                while win32event.WaitForSingleObject(process, 50) == win32con.WAIT_TIMEOUT:
                    checkpoint()
                    if time.perf_counter() >= deadline:
                        raise subprocess.TimeoutExpired(argv, timeout)
                code = win32process.GetExitCodeProcess(process)
            else:
                import signal
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, start_new_session=True)
                while process.poll() is None:
                    checkpoint()
                    if time.perf_counter() >= deadline:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    time.sleep(0.05)
                code = process.returncode
            checkpoint()
            stdout.seek(0)
            stderr.seek(0)
            result = subprocess.CompletedProcess(argv, code, stdout.read(1024 * 1024).decode(errors="replace"), stderr.read(1024 * 1024).decode(errors="replace"))
            if check:
                result.check_returncode()
            return result
        finally:
            if os.name == "nt":
                if process is not None:
                    # Also handles assignment failure before the job owns the process.
                    if win32process.GetExitCodeProcess(process) == 259:
                        win32api.TerminateProcess(process, 1)
                if job is not None:
                    job.Close()
                if thread is not None:
                    thread.Close()
                if process is not None:
                    process.Close()
            elif process is not None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=1)
