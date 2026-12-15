"""Private model profiles and bounded model discovery. API keys are write-only."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from time import monotonic
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.adapters.llm import OpenAICompatibleAnalyzer, candidate_base_urls, configured_llm_key, normalize_base_url, SUPPORTED_PROTOCOLS
from app.config import Settings
from app.errors import WorkflowError
from app.url_safety import PublicOnlyTransport, UnsafeURL


class ModelProfile(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: str = Field(default='custom',min_length=1,max_length=64)
    base_url: str = Field(default='',max_length=2048)
    model: str = Field(default='',max_length=256)
    protocol: str = 'chat_completions'
    api_key: SecretStr | None = None


def _scope(settings: Settings, owner: str | None) -> str | None:
    if owner and owner.startswith('account:'): return owner
    if settings.auth_password_hash: return 'admin:'+settings.auth_username
    return 'client:'+owner if owner else None


def _base(raw: str) -> str:
    value=normalize_base_url(raw)
    try:
        parsed=urlsplit(value)
        if (not parsed.hostname or parsed.scheme not in ('http','https') or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or any(c.isspace() or ord(c)<32 for c in value) or '\\' in value): raise ValueError()
        if parsed.port is not None and not 1<=parsed.port<=65535: raise ValueError()
    except ValueError:
        raise ValueError('请填写有效的 API Base URL，不包含账号密码、查询参数或片段。') from None
    return value


class LlmSettingsStore:
    def __init__(self, settings: Settings):
        self.settings=settings
        self.path=Path(settings.db_path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS llm_profiles (
                owner TEXT PRIMARY KEY, provider TEXT NOT NULL, base_url TEXT NOT NULL,
                model TEXT NOT NULL, protocol TEXT NOT NULL, encrypted_key BLOB NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
            conn.execute("CREATE TABLE IF NOT EXISTS llm_server_defaults (owner TEXT PRIMARY KEY)")

    @contextmanager
    def connect(self):
        connection=sqlite3.connect(self.path,timeout=10)
        connection.row_factory=sqlite3.Row
        try:
            with connection: yield connection
        finally: connection.close()

    def _cipher(self, *, create=False):
        directory=self.path.parent/'secrets'
        path=directory/'llm-settings.key'
        if path.is_symlink() or directory.is_symlink(): raise WorkflowError('模型密钥存储路径无效。')
        if not path.exists() and create:
            directory.mkdir(mode=0o700,parents=True,exist_ok=True)
            fd,temporary=tempfile.mkstemp(prefix='llm-key-',dir=directory)
            try:
                with os.fdopen(fd,'wb') as output:
                    output.write(Fernet.generate_key());output.flush();os.fsync(output.fileno())
                try: os.link(temporary,path)
                except FileExistsError: pass
            finally: Path(temporary).unlink(missing_ok=True)
        try: return Fernet(path.read_bytes())
        except (OSError,ValueError): raise WorkflowError('无法读取模型加密密钥，请检查服务端私有密钥文件。') from None

    def _row(self, owner):
        scope=_scope(self.settings,owner)
        if not scope:return None
        with self.connect() as conn:
            row=conn.execute('''SELECT profiles.*, defaults.owner IS NOT NULL AS use_server_default
                FROM llm_profiles AS profiles LEFT JOIN llm_server_defaults AS defaults ON defaults.owner=profiles.owner
                WHERE profiles.owner=?''',(scope,)).fetchone()
        return dict(row) if row else None

    def load(self, owner):
        row=self._row(owner)
        if row is None or row['use_server_default']:return None
        try:
            secret=json.loads(self._cipher().decrypt(row.pop('encrypted_key')).decode())
            if secret['owner']!=row['owner']:raise ValueError()
            row['api_key']=secret['api_key']
        except (InvalidToken,ValueError,KeyError,TypeError):
            raise WorkflowError('模型凭据无法解密，请重新保存本账号的 API Key。') from None
        return row

    def public(self, owner):
        row=self._row(owner)
        default=self._server_model()
        options={'account_profile_saved':row is not None,'server_default_configured':default['configured']}
        if row and not row['use_server_default']:
            result={k:row[k] for k in ('provider','base_url','model','protocol')}
            return {**result,**options,'configured':True,'credential_saved':True,'source':'account',
                    'sync_scope':'browser' if row['owner'].startswith('client:') else 'account'}
        return {**default, **options}

    def _server_model(self):
        cfg=self.settings
        provider=cfg.llm_provider.lower()
        key=configured_llm_key(cfg, provider, cfg.llm_base_url)
        configured=bool(key) and provider!='mock'
        return {'configured':configured,'provider':provider,'base_url':cfg.llm_base_url,'model':cfg.llm_model,
                'protocol':cfg.llm_protocol,'credential_saved':False,'source':'server' if configured else 'none',
                'sync_scope':'account' if cfg.auth_password_hash else 'browser'}

    def set_source(self, owner, source):
        scope=_scope(self.settings,owner)
        if not scope:raise ValueError('客户端身份尚未就绪，请刷新后重试。')
        if source == 'server' and not self._server_model()['configured']:
            raise ValueError('服务器尚未配置默认模型。')
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not conn.execute('SELECT 1 FROM llm_profiles WHERE owner=?',(scope,)).fetchone():
                raise ValueError('当前账号没有已保存的模型配置。')
            if source == 'server':
                conn.execute('INSERT OR IGNORE INTO llm_server_defaults(owner) VALUES (?)',(scope,))
            else:
                conn.execute('DELETE FROM llm_server_defaults WHERE owner=?',(scope,))
        return self.public(owner)

    def save(self, owner, payload: ModelProfile):
        scope=_scope(self.settings,owner)
        if not scope:raise ValueError('客户端身份尚未就绪，请刷新后重试。')
        base=_base(payload.base_url)
        model=payload.model.strip()
        if not model:raise ValueError('请先选择模型，或填写接口提供的模型 ID。')
        if payload.protocol not in SUPPORTED_PROTOCOLS:raise ValueError('不支持的接口协议。')
        if urlsplit(base).hostname=='api.deepseek.com' and any(c.isspace() for c in model):
            raise ValueError('请选择接口返回的模型 ID，不能使用模型显示名称。')
        secret=payload.api_key.get_secret_value().strip() if payload.api_key else ''
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute('SELECT * FROM llm_profiles WHERE owner=?',(scope,)).fetchone()
            if not secret:
                if not row:raise ValueError('首次保存需要填写 API Key。')
                if row['base_url']!=base or row['provider']!=payload.provider:
                    raise ValueError('接口地址或服务商已更改，请重新填写 API Key。')
                encrypted=row['encrypted_key']
            else:
                if not 4<=len(secret)<=4096 or any(not 33<=ord(c)<=126 for c in secret):
                    raise ValueError('API Key 格式无效。')
                encrypted=self._cipher(create=True).encrypt(json.dumps({'owner':scope,'api_key':secret}).encode())
            conn.execute('''INSERT INTO llm_profiles(owner,provider,base_url,model,protocol,encrypted_key)
                VALUES(?,?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET provider=excluded.provider,
                base_url=excluded.base_url,model=excluded.model,protocol=excluded.protocol,
                encrypted_key=excluded.encrypted_key,updated_at=CURRENT_TIMESTAMP''',
                (scope,payload.provider,base,model,payload.protocol,encrypted))
            conn.execute('DELETE FROM llm_server_defaults WHERE owner=?',(scope,))
        return self.public(owner)

    def clear(self, owner):
        scope=_scope(self.settings,owner)
        if not scope:raise ValueError('客户端身份尚未就绪，请刷新后重试。')
        with self.connect() as conn:
            conn.execute('DELETE FROM llm_profiles WHERE owner=?',(scope,))
            conn.execute('DELETE FROM llm_server_defaults WHERE owner=?',(scope,))
        return self.public(owner)


def analyzer_for(settings: Settings, owner: str | None):
    saved=LlmSettingsStore(settings).load(owner)
    if saved:
        return OpenAICompatibleAnalyzer(settings,provider=saved['provider'],base_url=saved['base_url'],
            model=saved['model'],protocol=saved['protocol'],api_key=saved['api_key'])
    return OpenAICompatibleAnalyzer(settings)


def credentials_for(settings: Settings, owner: str | None, payload: ModelProfile):
    """Stored keys are bound to their destination, never to arbitrary request URLs."""
    explicit=payload.api_key.get_secret_value().strip() if payload.api_key else ''
    if explicit:
        if not 4<=len(explicit)<=4096 or any(not 33<=ord(c)<=126 for c in explicit):raise ValueError('API Key 格式无效。')
        return {'provider':payload.provider,'base_url':_base(payload.base_url),'protocol':payload.protocol,
                'model':payload.model,'api_key':explicit,'trusted':False}
    store=LlmSettingsStore(settings)
    saved=store.load(owner)
    if saved:
        if (payload.base_url and _base(payload.base_url)!=saved['base_url']) or (payload.provider!=saved['provider']):
            raise ValueError('接口地址或服务商已更改，请重新填写 API Key 后拉取或测试。')
        return {**saved,'protocol':payload.protocol,'model':payload.model or saved['model'],'trusted':False}
    public=store.public(owner)
    if not public['configured']:raise ValueError('请先填写 API Key，或保存本账号的模型配置。')
    if (payload.base_url and _base(payload.base_url)!=normalize_base_url(public['base_url'])) or payload.provider!=public['provider']:
        raise ValueError('使用其他接口需要填写自己的 API Key。')
    default=OpenAICompatibleAnalyzer(settings)
    return {**public,'api_key':default._api_key(),'trusted':True}


def model_catalog(settings: Settings, owner: str | None, payload: ModelProfile):
    if payload.protocol not in SUPPORTED_PROTOCOLS:raise ValueError('不支持的接口协议。')
    config=credentials_for(settings,owner,payload)
    secret=config['api_key']
    messages=config['protocol']=='messages'
    headers={'x-api-key':secret,'anthropic-version':'2023-06-01'} if messages else {'Authorization':'Bearer '+secret}
    transport=httpx.HTTPTransport(trust_env=False) if config['trusted'] else PublicOnlyTransport()
    models={}
    candidates=candidate_base_urls(config['base_url'])
    deadline=monotonic()+25
    try:
        with httpx.Client(transport=transport,trust_env=False,follow_redirects=False,timeout=15) as client:
            for candidate_index,base in enumerate(candidates):
                endpoint=base+'/models'
                after=None
                for page in range(10):
                    remaining=deadline-monotonic()
                    if remaining<=0:
                        if models:return {'models':list(models.values()),'endpoint':endpoint,'has_more':True}
                        raise WorkflowError('拉取模型列表超时，请稍后重试。')
                    params={'limit':100} if messages else {}
                    if after:params['after_id']=after
                    with client.stream('GET',endpoint,headers=headers,params=params,timeout=min(15,remaining)) as response:
                        if response.status_code in (404,405) and candidate_index<len(candidates)-1:break
                        errors={401:'API Key 无效或已过期。',403:'该 Key 没有读取模型列表的权限。',
                                404:'该接口不支持模型列表，请手动填写模型 ID。',405:'该接口不支持模型列表，请手动填写模型 ID。',
                                429:'模型接口请求过于频繁，请稍后重试。'}
                        if response.status_code!=200:
                            raise WorkflowError(errors.get(response.status_code,f'拉取模型列表失败（HTTP {response.status_code}），请稍后重试。'))
                        raw=bytearray()
                        for chunk in response.iter_bytes():
                            if monotonic()>deadline:
                                raise WorkflowError('拉取模型列表超时，请稍后重试。')
                            raw.extend(chunk)
                            if len(raw)>2*1024*1024:raise WorkflowError('模型列表响应过大，请检查接口地址。')
                    try:data=json.loads(raw)
                    except (ValueError,UnicodeError):raise WorkflowError('接口未返回有效的模型列表，请检查 Base URL 或手动填写模型 ID。') from None
                    if not isinstance(data,dict) or not isinstance(data.get('data'),list):
                        raise WorkflowError('接口未返回有效的模型列表，请检查 Base URL 或手动填写模型 ID。')
                    for item in data['data'][:1000]:
                        if not isinstance(item,dict):continue
                        identifier=item.get('id')
                        if not isinstance(identifier,str) or not identifier.strip() or len(identifier)>256 or secret in identifier:continue
                        name=item.get('display_name') or item.get('name') or identifier
                        if not isinstance(name,str) or secret in name:name=identifier
                        models.setdefault(identifier,{'id':identifier,'name':name[:256]})
                        if len(models)>=1000:break
                    more=bool(data.get('has_more'))
                    next_id=data.get('last_id')
                    if not messages or not more or len(models)>=1000 or not isinstance(next_id,str) or next_id==after:
                        return {'models':list(models.values()),'endpoint':endpoint,'has_more':more}
                    after=next_id
                else:return {'models':list(models.values()),'endpoint':endpoint,'has_more':True}
    except UnsafeURL:raise ValueError('模型列表地址必须是公网 HTTP(S) 地址，不能访问本机或内网。') from None
    except httpx.TimeoutException:raise WorkflowError('拉取模型列表超时，请稍后重试。') from None
    except httpx.RequestError:raise WorkflowError('无法连接模型接口，请检查地址和网络后重试。') from None
    raise WorkflowError('该接口不支持模型列表，请手动填写模型 ID。')
