"""Only adapters bundled with the plugin describe writable locations."""
import json
import os
import re
import stat
from pathlib import Path
from safeio import HOME, MAX, COUNT, TOTAL, check, files, folder, info, read, sha, VaultError

TRUST = Path('/d/SvnIso/store')
MIG = 'antigravity-migrated'
MIGROOT = HOME/'.gemini/config/plugins/migrated-settings'
MEM = HOME/'.codex/claude-import'
ADAPTERS = {}
for a in json.loads(Path(__file__).with_name('adapters.json').read_text()):
    check(re.fullmatch('[a-z][a-z0-9-]{0,35}',a['id']) and a['id'] not in (*ADAPTERS,'auto',MIG))
    check(re.fullmatch(r'\.[a-z][a-z0-9_-]+',a['root']) and
          a['root'] not in ('.local','.ssh','.config','.gnupg','.aws'))
    check(re.fullmatch(r'(?:[a-z][a-z0-9_-]*/)*skills',a['skills']))
    check(re.fullmatch(r'[A-Za-z0-9_-]+\.md',a['rules']))
    check(all(b['root']!=a['root'] for b in ADAPTERS.values()))
    ADAPTERS[a['id']] = a
SOURCES = [*ADAPTERS,MIG]
TYPES = ('skills','rules','memory','sessions')
EXT = set('md mdx txt rst json jsonc toml yaml yml ini cfg xml csv tsv py sh bash zsh js mjs cjs ts tsx jsx ps1 bat cmd rb lua cs go rs java html css scss sql svg png jpg jpeg webp gif ico patch diff snap snapshot bak tmpl j2'.split())
DENY = re.compile(r'(?:^|[._ -])(?:auth|oauth|login|api[-_]?keys?|access[-_]?keys?|tokens?|passwords?|passwd|secrets?|credentials?|cookies?|session[-_]?keys?|id_rsa|id_ed25519|private[-_]?key|env)(?:[._ -]|$)',re.I)
_PATTERN = re.compile(rb'''(?ix)
    -----BEGIN[ A-Z0-9]{0,48}PRIVATE[ ]KEY-----|
    \b(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9_]{14,}|github_pat_[a-z0-9_]{12,}|AKIA[A-Z0-9]{16}|AIza[\w-]{30,}|xox[baprs]-[\w-]{12,}|eyJ[\w-]{12,}\.eyJ[\w-]{10,}\.[\w-]+)|
    \b(?:bearer|authorization:\s*basic)\s+[a-z0-9._~+/-]{8,}|
    (?<![a-z0-9])(?:(?:api|private|access|secret)[_ -]?key|(?:access|refresh|id|auth)?[_ -]?token|password|passwd|secret|client_secret|cookie|authorization)["']?\s*[:=]\s*["']?[a-z0-9_+/!@.~-]{3,}|
    ://[^\s/:]+:[^\s/@]+@
''',re.M)
_HINTS = b"private sk- ghp_ gho_ ghu_ ghs_ ghr_ github_pat_ akia aiza xox eyj bearer authorization key token password passwd secret cookie ://".split()

def sensitive(data):
    # Fast negative path for large transcripts and assets.
    lower = data.lower()
    return any(h in lower for h in _HINTS) and _PATTERN.search(data)

MASK = '【已脱敏】'.encode()
IGNORED = {'.system','system','__pycache__','.cache','cache','.pytest_cache',
           '.mypy_cache','.ruff_cache','.pytest-cache','.tox','node_modules'}
_PEM = re.compile(rb'-----(BEGIN|END)[ A-Z0-9]{0,48}PRIVATE KEY-----',re.I)
_PEM_LINE = re.compile(rb'[ \t>]*(?:(?:Proc-Type|DEK-Info):[^\r\n]*|[A-Za-z0-9+/]{8,}={0,2}|[A-Za-z0-9+/]{2,7}={1,2})?[ \t]*\r?(?:\n|$)',re.I)
_URL = re.compile(rb'://[^\s/:]+:[^\s/@]+@')
_FIELD = re.compile(r'''(?ix)
    (?<![a-z0-9])(?P<label>(?:(?P<header>cookie|authorization)|
    (?:api|private|access|secret)[_ -]?key|(?:access|refresh|id|auth)?[_ -]?token|
    password|passwd|secret|client_secret|密码|密钥|令牌|口令)["']?\s*(?:[:=]|：)(?!=)\s*)
    (?!【已脱敏】|\s)
    (?:"(?:\\[^\n]|[^"\\\r\n])*(?:"|(?=\r?$))|
       '(?:\\[^\n]|[^'\\\r\n])*(?:'|(?=\r?$))|
       [\x60][^\x60\r\n]*[\x60]|
       (?(header)[^\r\n]+|(?:bearer[ \t]+|basic[ \t]+)?[^\s，。；！？]+))
''',re.M|re.ASCII)
_SESSION_HINTS = _HINTS+'密码 密钥 令牌 口令'.encode().split()

def mask_keys(data):
    # 成对的私钥标记整体替换。截断的转写只遮住当前行和紧随的密钥行。
    result = bytearray()
    offset = 0
    while start := _PEM.search(data,offset):
        if start[1].lower()==b'end':
            result.extend(data[offset:start.end()])
            offset = start.end()
            continue
        result.extend(data[offset:start.start()])
        result.extend(MASK)
        end = _PEM.search(data,start.end())
        if end and end[1].lower()==b'end':
            offset = end.end()
            continue
        newline = data.find(b'\n',start.end())
        offset = newline+1 if newline>=0 else len(data)
        while offset<len(data) and (line := _PEM_LINE.match(data,offset)):
            offset = line.end()
        result.extend(b'\n')
    result.extend(data[offset:])
    return bytes(result)

def redact_session(data):
    # 仅处理内存中的备份副本，脱敏必须早于哈希、差异预览和对象写入。
    lower = data.lower()
    if not any(h in lower for h in _SESSION_HINTS):
        return data
    if b'-----begin' in lower:
        data = mask_keys(data)
    if b'://' in data:
        data = _URL.sub(b'://'+MASK+b'@',data)
    data = _FIELD.sub(lambda m:m['label']+'【已脱敏】',data.decode('utf-8')).encode()
    # 独立令牌和其余命中仍按公共规则处理，写入前由 safe_data 再检查。
    return _PATTERN.sub(MASK,data)

START = '<!-- agent-vault:begin '
END = '<!-- agent-vault:end -->'
BLOCK = re.compile(r'<!-- agent-vault:begin ([a-f0-9]{64}) -->\n(.*?)\n<!-- agent-vault:end -->',re.S)
SEARCH = re.compile(r'<!--\s*project-search\b.*?-->.*?<!--\s*/project-search\s*-->',re.S|re.I)

def clean_rule(b):
    text = b.decode('utf-8-sig')
    check('\x00' not in text,"规则不是纯文本")
    text = SEARCH.sub('',text)
    matches = list(BLOCK.finditer(text))
    check(len(matches)<=1,"重复的资料库标记")
    for m in matches:
        check(sha(m[2].encode())==m[1],"资料库指引被编辑")
        text = text.replace(m[0],'')
    check(not re.search(r'<!--\s*/?(?:project-search|agent-vault)\b',text,re.I),"规则标记不完整")
    return text.strip().encode()

def component(name):
    return (name and not re.search(r'[\ud800-\udfff\u202a-\u202e\u2066-\u2069]',name) and len(name.encode())<=240 and name==name.strip() and
            (not name.startswith('.') or name in ('.snapshots','.snapshot')) and
            name.lower() not in ('node_modules','__pycache__','venv','cache','system') and
            not re.search(r'[\\/:\x00-\x1f\x7f]',name) and not DENY.search(
                re.sub(r'(?i)-env(?=-|\.md$)', '-environment', name) if name.lower().endswith('.md') else name))

def session_name(name):
    # 会话标题可能描述敏感主题。可疑文件名使用稳定别名，仍按原有目录和文件类型限制读取。
    if (not name.startswith('.') and name.lower().endswith(('.md','.txt')) and
            (DENY.search(name) or sensitive(os.fsencode(name)))):
        return 'session-'+sha(os.fsencode(name))[:24]+Path(name).suffix
    return name

def allowed(kind,path):
    parts = path.split('/')
    if len(path.encode())>800 or len(parts)>18 or not all(component(x) for x in parts):
        return False
    if kind=='sessions' and session_name(parts[-1])!=parts[-1]:
        return False
    if kind=='rules':
        return path=='preferences.md'
    if kind=='skills':
        return len(parts)>1 and not parts[0].startswith('.') and Path(path).suffix[1:].lower() in EXT
    return path.lower().endswith('.md') or (kind=='sessions' and path.lower().endswith('.txt'))

def safe_data(kind,data,path):
    # 飞书多维表格的 base 标识只用于定位表格。仍检查它的值和脚本的其余内容。
    scan = data
    if kind=='skills' and path=='windows-host-bridge/scripts/ship_fix.py':
        scan = re.sub(rb"""(?m)^BASE_TOKEN(?=[ \t]*=[ \t]*['"][a-zA-Z0-9_]{15,40}['"][ \t]*\r?$)""",
                      b'FEISHU_TABLE_ID',data)
    check(len(data)<=MAX and not sensitive(scan),"疑似含凭据或文件过大")
    if kind!='skills' or path.endswith('/SKILL.md'):
        check(b'\x00' not in data)
        data.decode('utf-8')
    if kind=='rules':
        check(clean_rule(data)==data and data,"规则含受保护标记或格式不正确")

def trusted(path):
    with folder(path.parent) as fd:
        link = os.readlink(path.name,dir_fd=fd)
    resolved = Path(os.path.abspath(path.parent/link))
    check(resolved.is_relative_to(TRUST) and resolved!=TRUST,"链接不在可信技能根内")
    return resolved

def collect():
    rows,objects,skipped = [],{},[]
    size = 0
    def skip(p,why="非白名单、链接或不可读"):
        if p.is_relative_to(MEM/'sessions'):
            p = p.with_name(session_name(p.name))
        label = str(p.relative_to(HOME)) if p.is_relative_to(HOME) else p.name
        skipped.append(dict(path=label.encode('utf-8','replace').decode(),reason=why))
    def listing(path):
        try:
            return files(path)
        except OSError:
            skip(path)
            return []
    def add(src,kind,rel,p):
        nonlocal size
        try:
            check(allowed(kind,rel),"不在白名单")
            b,mode = read(p)
            if b is None:
                return
            if kind=='rules':
                b = clean_rule(b)
                if not b:
                    return
            elif kind=='sessions':
                b = redact_session(b)
            safe_data(kind,b,rel)
        except (OSError,UnicodeError,VaultError) as e:
            skip(p,str(e) if isinstance(e,VaultError) else '不可读或链接')
            return
        key = sha(b)
        if key not in objects:
            size += len(b)
            objects[key] = b
        check(size<=TOTAL and len(rows)<COUNT,"资料量超出单份备份上限")
        rows.append(dict(source=src,kind=kind,path=rel,sha=key,executable=bool(kind=='skills' and mode&0o100)))
    def walk(src,kind,base,rel=''):
        for name in listing(base):
            if name.lower() in IGNORED or name.lower().endswith(('.pyc','.pyo')):
                continue
            p = base/name
            try:
                st = info(p)
                if kind=='sessions' and st and stat.S_ISREG(st.st_mode):
                    name = session_name(name)
                file = rel+'/'+name if rel else name
                if not component(name) or file.count('/')>=18:
                    skip(p)
                    continue
                if st and stat.S_ISDIR(st.st_mode):
                    walk(src,kind,p,file)
                elif st and stat.S_ISREG(st.st_mode):
                    add(src,kind,file,p)
                else:
                    skip(p)
            except OSError:
                skip(p)
    for src in SOURCES:
        if src==MIG:
            skills,rules = MIGROOT/'skills',MIGROOT/'rules/claude-habits.md'
        else:
            a = ADAPTERS[src]
            base = HOME/a['root']
            skills,rules = base/a['skills'],base/a['rules']
        add(src,'rules','preferences.md',rules)
        for name in listing(skills):
            if name.lower() in IGNORED:
                continue
            p = skills/name
            try:
                check(component(name) and not name.startswith('.'))
                st = info(p)
                if src=='claude' and st and stat.S_ISLNK(st.st_mode):
                    p = trusted(p)
                check(info(p/'SKILL.md') is not None)
                start = len(rows)
                walk(src,'skills',p,name)
                if not any(r['path']==name+'/SKILL.md' for r in rows[start:]):
                    del rows[start:]
                    skip(p,"缺少可用的 SKILL.md")
            except (OSError,VaultError):
                skip(p)
    walk('codex','memory',MEM/'memory')
    walk('codex','sessions',MEM/'sessions')
    projects = HOME/'.claude/projects'
    for name in listing(projects):
        if component(name):
            walk('claude','memory',projects/name/'memory',name)
    return rows,{r['sha']:objects[r['sha']] for r in rows},skipped
