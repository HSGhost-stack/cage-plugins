"""Linux filesystem primitives. Walk trusted absolute paths one directory fd at a time."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat

HOME = Path.home()
ROOT = HOME/'.local/share/agent-vault'
SHARED = Path('/e/CageProfile-downloads')
LOCAL = ROOT/'exports'
MB = 1024*1024
MAX = 12*MB
TOTAL = 192*MB
COUNT = 12000
DIR = os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW

class VaultError(Exception):
    pass

def check(ok, msg="资料格式不正确或超出安全限制"):
    if not ok:
        raise VaultError(msg)

def sha(b):
    return hashlib.sha256(b).hexdigest() if b is not None else None

def encode(x):
    return json.dumps(x,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()

@contextlib.contextmanager
def folder(path, create=False):
    check(path.is_absolute() and '..' not in path.parts)
    fd = os.open('/', DIR)
    try:
        for name in path.parts[1:]:
            try:
                child = os.open(name, DIR, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name,0o700,dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)

def exists_dir(path):
    try:
        with folder(path):
            return True
    except FileNotFoundError:
        return False

def files(path):
    try:
        with folder(path) as fd:
            return sorted(os.listdir(fd))
    except FileNotFoundError:
        return []

def info(path):
    try:
        with folder(path.parent) as fd:
            return os.stat(path.name,dir_fd=fd,follow_symlinks=False)
    except FileNotFoundError:
        return None

def read_at(fd,name,limit):
    try:
        f = os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
    except FileNotFoundError:
        return None,None
    with os.fdopen(f,'rb') as stream:
        st = os.fstat(f)
        check(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and st.st_size<=limit,
              "文件过大、非普通文件或存在硬链接")
        data = stream.read(limit+1)
        check(len(data)==st.st_size and os.fstat(f).st_mtime_ns==st.st_mtime_ns,
              "读取时文件发生变化，请重试")
        return data,st.st_mode & 0o777

def read(path,limit=MAX):
    try:
        with folder(path.parent) as fd:
            return read_at(fd,path.name,limit)
    except FileNotFoundError:
        return None,None

def load(path,default=None):
    data = read(path)[0]
    return json.loads(data) if data is not None else default

ANY = object()
def write(path,data,mode=0o600,expect=ANY,create=True):
    """Stage in the destination directory. Never open a destination for truncation."""
    with folder(path.parent,create=create) as fd:
        name = path.name
        temp = '.vault-'+secrets.token_hex(12)
        staged = False
        try:
            if data is not None:
                f = os.open(temp,os.O_CREAT|os.O_WRONLY|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
                staged = True
                with os.fdopen(f,'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    if path.parent!=SHARED:
                        os.fchmod(f,mode)
                    os.fsync(f)
            old,perm = read_at(fd,name,MAX)
            if expect is not ANY:
                check((sha(old),perm)==expect,"目标已变化，请重新预览")
            if data is None:
                if old is not None:
                    os.unlink(name,dir_fd=fd)
            else:
                os.replace(temp,name,src_dir_fd=fd,dst_dir_fd=fd)
                staged = False
            if path.parent!=SHARED:
                os.fsync(fd)
        finally:
            if staged:
                os.unlink(temp,dir_fd=fd)

def save(path,obj):
    data = encode(obj)
    check(len(data)<=MAX)
    write(path,data)

def blob(key):
    check(isinstance(key,str) and len(key)==64 and all(c in '0123456789abcdef' for c in key))
    return ROOT/'objects'/key

def fetch(key):
    data = read(blob(key))[0]
    check(sha(data)==key,"备份文件缺失或校验失败")
    return data

def put(key,data):
    path = blob(key)
    if info(path):
        fetch(key)
    else:
        check(sha(data)==key)
        write(path,data,expect=(None,None))
