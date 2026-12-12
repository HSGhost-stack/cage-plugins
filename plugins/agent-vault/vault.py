"""Dispatch and serialize vault operations across processes and the local timer."""
from contextlib import contextmanager
import fcntl
import time
from safeio import HOME,ROOT,LOCAL,SHARED,folder,exists_dir,load,save,VaultError
from sources import ADAPTERS
import archive
import transfer

OPTIONS = ROOT/'auto.json'
INTERVAL = 3600

@contextmanager
def lock(create=False):
    if not create and not exists_dir(ROOT):
        yield
        return
    with folder(ROOT,create=create) as fd:
        fcntl.flock(fd,fcntl.LOCK_EX)
        yield

def settings():
    return load(OPTIONS,dict(enabled=False))

def auto(enabled):
    obj = dict(enabled=enabled,last=time.time())
    save(OPTIONS,obj)
    return obj

def tick():
    with lock():
        obj = settings()
        if obj.get('enabled') is not True or time.time()-obj.get('last',0)<INTERVAL:
            return
        obj['last'] = time.time()
        try:
            result = archive.backup('auto')
            obj.update(error=None,skipped=result['skipped_count'],changed=result['changed'])
        except Exception:
            obj.update(error="上次自动备份失败，请手动备份检查来源。")
        save(OPTIONS,obj)

def status():
    targets = []
    for a in ADAPTERS.values():
        try:
            present = exists_dir(HOME/a['root'])
            state = 'detected' if present else 'missing'
        except OSError:
            state = 'blocked'
        targets.append(dict(**a,detected=state=='detected',state=state))
    return dict(root=str(ROOT),versions=archive.versions(),restores=archive.points(),
                targets=targets,auto=settings(),local=str(LOCAL),shared=str(SHARED))

HANDLERS = dict(status=status,backup=archive.backup,diff=archive.diff,auto=auto,
                preview=transfer.preview,apply=transfer.apply,rollback=transfer.rollback,
                export_zip=archive.export_zip,import_zip=archive.import_zip,
                search=archive.lookup,read=archive.lookup)
def dispatch(name,arguments):
    try:
        with lock(name in ('backup','import_zip','auto')):
            return HANDLERS[name](**arguments)
    except OSError as e:
        raise VaultError("目录含链接、文件不可访问或空间不足，请检查后重试") from e
