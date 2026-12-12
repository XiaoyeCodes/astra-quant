"""Local lease held for the lifetime of the single automatic clock for this data root."""
from __future__ import annotations

import os
from pathlib import Path


class InUse(RuntimeError):
    pass


class Lease:
    def __init__(self,root):
        self.path=Path(root)/"studio"/"runtime.lock"
        self.file=None

    def acquire(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        fp=self.path.open("a+b")
        try:
            if fp.tell()==0:
                fp.write(b"\0")
                fp.flush()
            fp.seek(0)
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(fp.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(fp.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            fp.close()
            raise InUse("同一数据目录已有工作台服务，或该目录不支持本机文件锁。请检查当前进程。") from exc
        self.file=fp
        return self

    def close(self):
        if self.file:
            self.file.close()
            self.file=None

    def __enter__(self):
        return self.acquire()

    def __exit__(self,*_):
        self.close()
