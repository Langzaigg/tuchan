from typing import Any, ClassVar, Dict, List, Optional, Tuple, Union
from nonebot.config import Config as NBConfig
from pydantic import BaseModel, Extra, Field, validator
from nonebot import get_driver
from .logger import logger
from tempfile import NamedTemporaryFile
import yaml
from pathlib import Path
from .persona_loader import load_personas_from_directory
from ATRI.naturel_gpt_storage import nickname_directory

class GlobalConfig(NBConfig, extra=Extra.allow):
    """Plugin Config Here

    注意：extra 必须为 allow。nonebot2 >= 2.4 的 BaseSettings.__init__ 会写入
    `_env_file` 等实例属性，pydantic v1 在 extra != allow 时会拒绝该赋值。
    """
    ng_config_path: str = "config/naturel_gpt_config.yml"
    ng_dev_mode: bool = False
    ng_endpoint_nicknames: Optional[List[str]] = None
    ng_persona_dir: Optional[str] = None
    ng_endpoint_data_dir: Optional[str] = None
    ng_endpoint_proxy: str = ""
    ng_archive_fallback_dir: Optional[str] = None
    ng_shared_draw_db: Optional[str] = None
    ng_base_config_path: Optional[str] = None
    """接入点覆盖层模式下的主配置路径；为空表示 ng_config_path 就是完整配置（单文件模式）。"""
    ng_shared_nas: Optional[Dict[str, str]] = None
    """NaturelGPTShared/主配置解析出的 NAS 共用字段，加载时覆盖进生效配置（不回写文件）。"""

class PresetConfig(BaseModel, extra=Extra.ignore):
    """人格预设配置项"""
    preset_key:str
    is_locked:bool = False
    is_default:bool = False
    is_only_private:bool = False
    """此预设是否仅限私聊"""
    bot_self_introl:str = ''


class ContextSummaryPressureConfig(BaseModel, extra=Extra.forbid):
    max_rounds: Optional[int] = Field(None, ge=2)
    """请求侧硬轮数上限；null 按基础窗口和连续对话余量推导。"""
    round_headroom: int = Field(2, ge=0)
    """距硬轮数上限还有多少轮时可以启动摘要。"""
    token_budget_ratio: float = Field(0.875, gt=0, le=1)
    """估算输入达到 token 预算的此比例时可以启动摘要。"""


class ContextSummaryIdleConfig(BaseModel, extra=Extra.forbid):
    minutes: float = Field(30, gt=0)
    """会话及邮箱收尾后等待的静默分钟数。"""
    keep_rounds: Optional[int] = Field(None, ge=1)
    """空闲压缩保留的原始轮数；null 保留正常目标的一半（向上取整）。"""
    min_saved_tokens: int = Field(2048, ge=0)
    """发起空闲压缩前预计至少净省的 token 数。"""


class ContextSummaryConfig(BaseModel, extra=Extra.forbid):
    enabled: bool = False
    target_chars: int = 800
    """摘要字数软目标，profile 的 max_summary_tokens 可覆盖。"""
    pressure: ContextSummaryPressureConfig = Field(default_factory=ContextSummaryPressureConfig)
    idle: ContextSummaryIdleConfig = Field(default_factory=ContextSummaryIdleConfig)


# profile 的 `postprocess` 数组支持的开关（顺序仅作文档展示，含义见 AGENTS.md）
PROFILE_FLAG_CHOICES = (
    "strip_thought_prefix",  # 剥离网关塞进 content 的英文思考前缀
    "think_leak_retry",      # 没回 reasoning_content 且正文过长时原样重发一次
    "no_think",              # 注入 /no_think
    "keep_reasoning",        # 历史 reasoning 原样保留
    "no_stream",             # 固定非流式（等价 enable_stream: false）
)

class Config(BaseModel, extra=Extra.ignore):
    """ng 配置数据，默认保存为 naturel_gpt_config.yml"""
    OPENAI_API_KEYS: List[str] = []
    """OpenAI API Key 列表（旧格式兼容，有 OPENAI_PROFILES 时可省略）"""
    OPENAI_TIMEOUT: int = 60
    """OpenAI 请求超时时间（旧格式兼容，有 OPENAI_PROFILES 时可省略）"""
    OPENAI_PROXY_SERVER: str = ''
    """请求OpenAI的代理服务器（旧格式兼容，有 OPENAI_PROFILES 时可省略）"""
    OPENAI_BASE_URL: str = 'https://api.openai.com/v1'
    """请求OpenAI的基础URL（旧格式兼容，有 OPENAI_PROFILES 时可省略）"""
    OPENAI_PROFILES: Dict[str, Any] = {}
    """多组 OpenAI 配置：键=profile 名，值=模型配置 dict；另有 `default: <profile 名>` 作默认指针"""
    OPENAI_ACTIVE_PROFILE: str = ""
    """（旧字段）默认配置名；现在优先读 OPENAI_PROFILES 的 `default` 指针，本字段仅作兼容回落"""

    # ---- OPENAI_PROFILES 默认配置指针 ----
    # OPENAI_PROFILES 的键是 profile 名，值有两种形态：
    #   1. dict —— 真实模型配置（api_keys/base_url/model/...）；
    #   2. str  —— 仅 DEFAULT_PROFILE_KEY 这一个键，值是**默认模型配置的名字**（指针）。
    # 指针取代了过去「一个名叫 default 的独立模型配置」的写法：默认模型只维护一份，
    # 想换默认就改指针的值。指针对 dict 形态的 `default`（老配置）保持兼容。
    # ⚠️ 下面这些 helper 必须是 Config 的方法：各模块里 `config` 拿到的是 Config 实例
    # （`from .config import config`），不是 config 模块，写成模块级函数调用会 AttributeError。
    DEFAULT_PROFILE_KEY: ClassVar[str] = "default"
    """OPENAI_PROFILES 内的默认指针键：值为真实 profile 名，指向默认使用的模型配置。"""

    REASONING_EFFORT_CHOICES: ClassVar[tuple] = ("low", "medium", "high", "max")
    """`rg model <profile> <effort>` 可选的思考强度（原样透传给 provider 的 reasoning_effort）；
    不在名单内的值一律拒绝，避免把非法参数发给上游换回 400。"""

    REASONING_EFFORT_DEFAULT_TOKEN: ClassVar[str] = "default"
    """显式「不传思考参数」档：会话存这个值时，请求里完全省略 reasoning_effort，
    由供应商自己决定思考强度（压过 profile 里配置的 reasoning_effort）。"""

    REASONING_EFFORT_FOLLOW_TOKEN: ClassVar[str] = "auto"
    """「跟随配置」档：清除会话覆盖，回到 profile 里配置的 reasoning_effort。"""

    def get_profile_names(self) -> List[str]:
        """全部真实 profile 名（跳过 default 指针这类非 dict 值）"""
        return [name for name, value in (self.OPENAI_PROFILES or {}).items() if isinstance(value, dict)]

    def get_default_profile_name(self) -> str:
        """解析默认 profile 名：default 指针 → 旧字段 OPENAI_ACTIVE_PROFILE → 第一个真实 profile。

        指针值无效（指向不存在的 profile，或指向自己）时自动往后回落，取不到返回空串。"""
        names = self.get_profile_names()
        pointer = (self.OPENAI_PROFILES or {}).get(self.DEFAULT_PROFILE_KEY)
        if isinstance(pointer, str) and pointer in names:
            return pointer
        legacy = self.OPENAI_ACTIVE_PROFILE or ""
        if legacy in names:
            return legacy
        return names[0] if names else ""

    def resolve_profile_name(self, name: str = "") -> str:
        """把会话里存的 profile 名解析成真实 profile 名。

        空值 / 存的是指针键名（如历史数据里的 "default"）/ 配置已改名删名的旧名字，
        一律回落到默认 profile。"""
        names = self.get_profile_names()
        candidate = str(name or "").strip()
        if candidate in names:
            return candidate
        if candidate and candidate != self.DEFAULT_PROFILE_KEY:
            logger.warning(f"profile '{candidate}' 不存在，回落到默认 profile")
        return self.get_default_profile_name()

    def get_profile(self, name: str = "") -> Dict[str, Any]:
        """按名字取真实 profile 配置（指针名/失效名会自动解析）；无可用配置返回空 dict。

        注意：返回值恒为 dict，调用方不需要再判断 OPENAI_PROFILES 里存的是不是指针。"""
        value = (self.OPENAI_PROFILES or {}).get(self.resolve_profile_name(name))
        if not isinstance(value, dict):
            return {}
        profile = dict(value)
        if global_config.ng_endpoint_proxy and not profile.get("proxy"):
            profile["proxy"] = global_config.ng_endpoint_proxy
        return profile

    def profile_flags(self, profile: Dict[str, Any]) -> Dict[str, bool]:
        """把 profile 的后处理开关归一成布尔字典。

        新写法（推荐，配置精简）：`postprocess: [strip_thought_prefix, no_stream]`；
        旧的独立布尔字段（`think_leak_retry` / `no_think` / `keep_reasoning` /
        `strip_thought_prefix` / `enable_stream: false`）继续生效，老配置不用改。
        """
        flags = {name: False for name in PROFILE_FLAG_CHOICES}
        if not isinstance(profile, dict):
            return flags
        raw = profile.get("postprocess")
        if isinstance(raw, str):
            raw = [raw]
        for item in raw or []:
            key = str(item or "").strip().lower().replace("-", "_")
            if key in flags:
                flags[key] = True
        for key in ("strip_thought_prefix", "think_leak_retry", "no_think", "keep_reasoning"):
            if profile.get(key):
                flags[key] = True
        if profile.get("enable_stream") is False:
            flags["no_stream"] = True
        return flags

    def profile_enable_stream(self, profile: Dict[str, Any]) -> bool:
        """profile 是否走流式：`no_stream` 标志 / `enable_stream: false` 优先，否则跟随全局。"""
        if self.profile_flags(profile).get("no_stream"):
            return False
        value = (profile or {}).get("enable_stream")
        return bool(self.LLM_ENABLE_STREAM if value is None else value)

    REPLY_THROTTLE_TIME: int
    """回复间隔节流时间"""
    PRESETS: Dict[str, PresetConfig] = {}
    """运行时动态人格预设；不再从配置文件手写人格来源读取"""
    DEFAULT_PERSONA: str
    nickname: Optional[Union[str, List[str]]] = None
    """默认人格名；为空或不存在时使用首个已加载人格"""
    IGNORE_PREFIX: str
    """忽略前缀 以该前缀开头的消息将不会被处理"""
    CHAT_MODEL: str = ''
    """OpenAI 模型（旧格式兼容，有 OPENAI_PROFILES 时可省略）"""
    CHAT_MODEL_MINI: str = ''
    """OpenAI MINI模型（旧格式兼容，有 OPENAI_PROFILES 时可省略）"""
    CHAT_TOP_P: Optional[float] = None
    CHAT_TEMPERATURE: Optional[float] = None
    """温度越高越随机，不定义则不传入API"""
    CHAT_PRESENCE_PENALTY: Optional[float] = None
    """主题重复惩罚，不定义则不传入API"""
    CHAT_FREQUENCY_PENALTY: Optional[float] = None
    """复读惩罚，不定义则不传入API"""

    CHAT_MAX_SUMMARY_TOKENS: int = 800
    """单次总结最大token数（旧格式兼容，有 OPENAI_PROFILES 时可省略）"""
    REPLY_MAX_TOKENS: int = 4096
    """单次回复最大token数（旧格式兼容，有 OPENAI_PROFILES 时可省略）"""
    CONTEXT_TOKEN_BUDGET: int
    """上下文窗口token预算，控制prompt最大token数"""
    CONTEXT_WINDOW_SIZE: int
    """窗口压力触发摘要后保留的原始轮数，每条触发用户消息算一轮。"""
    CONTEXT_COMPRESS_THRESHOLD_RATIO: float
    """基础上下文窗口可额外保留的轮数比例，默认0.5"""
    CONTEXT_SUMMARY: ContextSummaryConfig = Field(default_factory=ContextSummaryConfig)

    @validator("CONTEXT_SUMMARY")
    def _validate_context_summary_windows(cls, summary: ContextSummaryConfig, values: Dict[str, Any]) -> ContextSummaryConfig:
        target_rounds = max(1, values.get("CONTEXT_WINDOW_SIZE", 1))
        if summary.pressure.max_rounds is not None and summary.pressure.max_rounds <= target_rounds:
            raise ValueError("pressure.max_rounds 必须大于 CONTEXT_WINDOW_SIZE")
        if summary.idle.keep_rounds is not None and summary.idle.keep_rounds > target_rounds:
            raise ValueError("idle.keep_rounds 不能大于 CONTEXT_WINDOW_SIZE")
        return summary

    IMPRESSION_TARGET_CHARS: int = 200
    """用户印象目标字数（提示词软限制，硬截断为2倍）"""
    TOOL_CONTEXT_TOKEN_BUDGET: int
    """工具消息token预算（工具循环内），超出时进入终端轮收尾"""

    LLM_ENABLE_STREAM: bool
    """是否使用流式响应"""
    LLM_SHOW_REASONING: bool
    """是否把模型 reasoning_content 发送到聊天中"""
    LLM_ENABLE_TOOLS: bool
    """是否启用原生工具调用"""
    LLM_DISABLED_TOOLS: List[str]
    """禁用的工具列表，填写工具模块名（如 browse_url、pixiv_search）"""
    LLM_MAX_TOOL_ROUNDS: int
    """单轮回复最多工具调用轮数"""
    LLM_MAX_TOTAL_TOOL_CALLS: int
    """单轮总工具调用次数上限"""
    LLM_TOOL_LOOP_MAX_SECONDS: int
    """工具调用循环总耗时上限（秒），超时进入终端收尾轮"""

    REPLY_ON_NAME_MENTION_PROBABILITY: float
    """是否在被提及时回复"""
    REPLY_ON_AT: bool
    """是否在被at时回复"""
    REPLY_ON_WELCOME: bool
    """是否在新成员加入时回复"""

    USER_MEMORY_SUMMARY_THRESHOLD: int
    """用户记忆阈值"""

    NG_DATA_PICKLE: bool
    """是否强制使用pickle，默认使用json"""
    NG_DATA_PATH: str
    """数据文件目录"""
    NG_LOG_PATH: str
    """日志文件目录"""
    CHAT_SAMPLE_GROUPS: List[str] = Field(default_factory=list)
    """按群和模型保留少量完整对话样本。留空关闭。"""

    @validator("CHAT_SAMPLE_GROUPS", pre=True, each_item=True)
    def _normalize_sample_group(cls, value: Any) -> str:
        return str(value).strip()

    ADMIN_USERID: List[str]
    """管理员QQ号"""
    FORBIDDEN_USERS: List[str]
    """拒绝回应的QQ号"""

    FORBIDDEN_GROUPS: List[str]
    """拒绝回应的群号"""

    WORD_FOR_WAKE_UP: List[str]
    """自定义触发词"""
    WORD_FOR_FORBIDDEN: List[str]
    """自定义禁止触发词"""

    RANDOM_CHAT_PROBABILITY: float
    """随机聊天概率"""

    NG_MSG_PRIORITY: int
    """消息响应优先级"""
    NG_BLOCK_OTHERS: bool
    """是否阻止其他插件响应"""
    NG_TO_ME: bool
    """响应命令是否需要@bot"""
    ENABLE_COMMAND_TO_IMG: bool
    """是否将rg相关指令转换为图片"""
    ENABLE_MSG_TO_IMG: bool
    """是否将机器人的回复转换成图片"""
    IMG_MAX_WIDTH: int
    """生成图片的最大宽度"""

    MEMORY_ACTIVE: bool
    """是否启用记忆功能"""
    MEMORY_MAX_LENGTH: int
    """记忆最大条数"""
    NG_ENABLE_MSG_SPLIT: bool
    """是否启用消息分割"""
    REPLY_SEGMENT_INTERVAL: float
    """分段消息发送最短间隔秒数"""
    REPLY_MAX_SEGMENTS: int
    """单次回复最多分段数，最后一段会接收剩余流式内容"""
    NG_ENABLE_AWAKE_IDENTITIES: bool
    """是否允许自动唤醒其它人格"""

    MULTIMODAL_ENABLE: bool
    """是否允许接收图片作为多模态输入"""
    MULTIMODAL_MAX_IMAGES: int
    """上下文中可见图片总数上限；超限时只保留当前触发消息中的图片（历史图全部回收，触发图按最旧优先裁到上限）"""
    MULTIMODAL_IMAGE_FRESH_MINUTES: int
    """图片有效期（分钟），统一适用于历史 / 群聊上下文 / 触发消息；过期判定按 30 分钟量化，整点和半点批量退场并重编号"""

    CONTEXT_BUFFER_SIZE: int
    """旧版非触发消息缓冲区大小（兼容字段；主路径窗口由 CONTEXT_WINDOW_SIZE 和 CONTEXT_COMPRESS_THRESHOLD_RATIO 计算）"""
    CONTEXT_BUFFER_MAX_AGE_MINUTES: int
    """非触发消息缓冲的时间衰减（分钟）：flush 时丢弃更早的条目，但至少保留 CONTEXT_BUFFER_MIN_LINES 条；0 表示不衰减"""
    CONTEXT_BUFFER_MIN_LINES: int
    """非触发消息缓冲时间衰减后至少保留的条数（保证话题连续性）"""

    TAVILY_API_KEY: List[str]
    """Tavily 搜索 API Key 列表，启动时自动选用额度剩余最多的 key"""
    BOCHA_API_KEY: str
    BOCHA_API_BASE: str
    BOCHA_SEARCH_COUNT: int
    WEB_FETCH_TIMEOUT: int
    WEB_FETCH_MAX_CHARS: int
    PLAYWRIGHT_TIMEOUT: int
    BANGUMI_ACCESS_TOKEN: str
    TOOL_PROXY: str
    """工具代理地址，如 socks5://127.0.0.1:7789，为空则不使用代理"""
    PIXIV_R18: int
    """Pixiv 搜索 R18 设置：0=关闭，1=开启，2=仅R18"""
    PIXIV_PIC_PROXY: str
    """Pixiv 图片反代地址，为空则使用原始地址"""
    PIXIV_EXCLUDE_AI: bool
    """是否排除 AI 生成的图片"""

    COMFYUI_BASE_URL: str
    """ComfyUI Anima 画图服务地址"""
    COMFYUI_ENABLED: bool
    """ComfyUI Anima 画图是否开启，启动时自动 health check 后设置"""
    ANIMA_CHARACTERS_ENABLE: bool
    """人设库带出：对话提到的角色（含发言者自己的名字）从上游 /anima/characters 读取人设注入上下文（只读）"""
    MOSS_ENABLE: bool
    """MOSS 画图（上游独立接口 /moss/*）：用户明确说用 moss 画图时，由摘要模型独立撰写提示词后出图"""

    EXTERNAL_DRAW_ENABLE: bool
    """外部画图总开关：为 false 时 generate_external_image 工具不注册、rg xdraw 指令回绝"""
    EXTERNAL_DRAW_ENDPOINTS: Dict[str, Dict[str, Any]]
    """外部画图端点表，键是模型别名（seed / nb3 / nb3c ...）。
    每个端点：protocol（images=Seedream 走 /v1/images/generations；chat=Nano Banana 走 /v1/chat/completions）、
    base_url、api_key、model、size（仅 images 协议）、timeout、aliases（额外别名列表）。"""
    EXTERNAL_DRAW_WHITELIST: Dict[str, List[str]]
    """外部画图白名单：群号 → 该群可用的模型别名列表，包含 moss。"""

    MANGA_IDLE_MINUTES: int
    """漫画模式下多少分钟未画图触发自动画图"""
    MANGA_IDLE_ROUNDS: int
    """漫画模式下多少轮对话未画图触发自动画图"""

    NAS_GAME_ROOT_PATH: str
    """NAS Galgame 合集根目录路径"""
    NAS_GAME_UPLOAD_PATH: str
    """NAS 游戏上传目录路径"""
    NAS_GAME_BASE_URL: str
    """NAS Galgame 合集下载基础 URL"""
    NAS_GAME_WHITELIST_GROUPS: List[str]
    """NAS Galgame 合集功能白名单群号"""
    NAS_GAME_SYNC_RECORDS_PATH: str
    """NAS 游戏同步服务记录文件路径（sync_records.json）"""

    UNLOCK_CONTENT_LIMIT: bool
    """解锁内容限制（全局默认值；每群可通过 rg nolimit on/off 独立覆盖，持久化存储）"""

    GROUP_CARD:bool
    """优先读取群名片"""

    NG_CHECK_USER_NAME_HYPHEN:bool # 如果用户名中包含连字符，ChatGPT会将前半部分识别为名字，但一般情况下后半部分才是我们想被称呼的名字, eg. 策划-李华
    """检查用户名中的连字符"""

    VERSION:str
    """配置文件版本信息"""
    
    DEBUG_LEVEL: int
    """debug level, [0, 1, 2, 3], 0 为关闭，等级越高debug信息越详细"""

# 配置文件模板(把全部默认值写到Config定义里比较乱，因此保留此默认值对象,作为真实的默认值)
CONFIG_TEMPLATE = {
    "OPENAI_API_KEYS": ['sk-xxxxxxxxxxxxx'],  # OpenAI API Key（旧格式兼容，有 OPENAI_PROFILES 时可省略）
    "OPENAI_TIMEOUT": 60,   # OpenAI 请求超时时间（旧格式兼容）
    'OPENAI_PROXY_SERVER': '',  # 请求OpenAI的代理服务器（旧格式兼容）
    'OPENAI_BASE_URL': 'https://api.openai.com/v1',  # 请求OpenAI的基础URL（旧格式兼容）
    'OPENAI_PROFILES': {},  # 多组模型配置：键=profile 名，值=配置 dict；`default: <profile 名>` 为默认指针
    'OPENAI_ACTIVE_PROFILE': '',  # （旧字段）默认配置名；已由 OPENAI_PROFILES 的 default 指针取代，仅兼容回落
    "REPLY_THROTTLE_TIME": 3,   # 回复间隔节流时间
    "PRESETS": {},
    "DEFAULT_PERSONA": "",
    'IGNORE_PREFIX': '#',   # 忽略前缀 以该前缀开头的消息将不会被处理
    'CHAT_MODEL': "gpt-4o",  # 旧格式兼容，有 OPENAI_PROFILES 时可省略
    'CHAT_MODEL_MINI': "gpt-4o-mini",  # 旧格式兼容
    'CHAT_TOP_P': None,  # 旧格式兼容，不定义则不传入API
    'CHAT_TEMPERATURE': None,  # 旧格式兼容，不定义则不传入API
    'CHAT_PRESENCE_PENALTY': None,  # 旧格式兼容，不定义则不传入API
    'CHAT_FREQUENCY_PENALTY': None,  # 旧格式兼容，不定义则不传入API
    'CHAT_MAX_SUMMARY_TOKENS': 512,  # 旧格式兼容
    'REPLY_MAX_TOKENS': 1024,  # 旧格式兼容
    'CONTEXT_TOKEN_BUDGET': 4096,  # 上下文窗口token预算
    'CONTEXT_WINDOW_SIZE': 16,  # 窗口压力触发摘要后的保留轮数
    'CONTEXT_COMPRESS_THRESHOLD_RATIO': 0.5,  # 基础上下文窗口可额外保留的轮数比例
    'CONTEXT_SUMMARY': ContextSummaryConfig().dict(),
    'IMPRESSION_TARGET_CHARS': 200,  # 用户印象目标字数（提示词软限制，硬截断为2倍）
    'TOOL_CONTEXT_TOKEN_BUDGET': 16384,  # 工具循环内工具+思考 token 预算，超出时进入终端轮收尾

    'LLM_ENABLE_STREAM': True,
    'LLM_SHOW_REASONING': False,
    'LLM_ENABLE_TOOLS': True,
    'LLM_DISABLED_TOOLS': [],  # 禁用的工具列表，填写工具模块名（如 browse_url、pixiv_search）
    'LLM_MAX_TOOL_ROUNDS': 3,
    'LLM_MAX_TOTAL_TOOL_CALLS': 15,
    'LLM_TOOL_LOOP_MAX_SECONDS': 180,  # 工具调用循环总耗时上限（秒），超时进入终端收尾轮

    'REPLY_ON_NAME_MENTION_PROBABILITY': 0,  # 被提及时回复概率
    'REPLY_ON_AT': True,            # 是否在被at时回复
    'REPLY_ON_WELCOME': True,       # 是否在新成员加入时回复

    'USER_MEMORY_SUMMARY_THRESHOLD': 12,  # 用户记忆阈值

    'NG_DATA_PICKLE': False,  # 强制使用pickle
    'NG_DATA_PATH': "./data/naturel_gpt/",  # 数据文件目录
    'NG_LOG_PATH': "./data/naturel_gpt/logs/",  # 扩展目录
    'CHAT_SAMPLE_GROUPS': [],  # 旧配置缺省不采集，由通用模板回填

    'ADMIN_USERID': ['123456'],  # 管理员QQ号
    'FORBIDDEN_USERS': ['123456'],   # 拒绝回应的QQ号
    'FORBIDDEN_GROUPS': ['123456'],   # 拒绝回应的群号

    'WORD_FOR_WAKE_UP': [],  # 自定义触发词
    'WORD_FOR_FORBIDDEN': [],  # 自定义禁止触发词

    'RANDOM_CHAT_PROBABILITY': 0,   # 随机聊天概率

    'NG_MSG_PRIORITY': 99,       # 消息响应优先级
    'NG_BLOCK_OTHERS': False,    # 是否阻止其他插件响应
    'NG_TO_ME':False,           # 响应命令是否需要@bot
    'ENABLE_COMMAND_TO_IMG': True,    #是否将rg相关指令转换为图片
    'ENABLE_MSG_TO_IMG': False,     #是否将机器人的回复转换成图片
    'IMG_MAX_WIDTH': 800,

    'MEMORY_ACTIVE': True,  # 是否启用记忆功能
    'MEMORY_MAX_LENGTH': 16,  # 记忆最大条数
    'NG_ENABLE_MSG_SPLIT': True,   # 是否启用消息分割
    'REPLY_SEGMENT_INTERVAL': 1.0,
    'REPLY_MAX_SEGMENTS': 5,
    'NG_ENABLE_AWAKE_IDENTITIES': True, # 是否允许自动唤醒其它人格

    'MULTIMODAL_ENABLE': True,
    'MULTIMODAL_MAX_IMAGES': 4,  # 可见图片总数上限，超限时只保留当前触发消息中的图片（历史图全部回收）
    'MULTIMODAL_IMAGE_FRESH_MINUTES': 60,  # 图片统一有效期（分钟），按 30 分钟量化批量过期

    'CONTEXT_BUFFER_SIZE': 10,
    'CONTEXT_BUFFER_MAX_AGE_MINUTES': 15,  # 非触发消息缓冲时间衰减（分钟）
    'CONTEXT_BUFFER_MIN_LINES': 3,  # 时间衰减后至少保留的条数

    'TAVILY_API_KEY': [],
    'BOCHA_API_KEY': '',
    'BOCHA_API_BASE': 'https://api.bochaai.com/v1/web-search',
    'BOCHA_SEARCH_COUNT': 20,
    'WEB_FETCH_TIMEOUT': 20,
    'WEB_FETCH_MAX_CHARS': 6000,
    'PLAYWRIGHT_TIMEOUT': 20,
    'BANGUMI_ACCESS_TOKEN': '',
    'TOOL_PROXY': '',
    'PIXIV_R18': 0,
    'PIXIV_PIC_PROXY': '',
    'PIXIV_EXCLUDE_AI': True,

    'COMFYUI_BASE_URL': 'http://127.0.0.1:8188',
    'COMFYUI_ENABLED': False,
    'ANIMA_CHARACTERS_ENABLE': True,  # 人设库带出（上游 /anima/characters，只读；与 COMFYUI_BASE_URL 同一服务）
    'MOSS_ENABLE': True,  # MOSS 画图（上游 /moss/*；用户明确说用 moss 画时才触发，提示词由摘要模型撰写）

    # 外部画图：按模型名分流。seed 走 /v1/images/generations（参考图用 image 数组），
    # nb3 / nb3c 走 /v1/chat/completions（参考图用 image_url 数组）。
    'EXTERNAL_DRAW_ENABLE': False,
    'EXTERNAL_DRAW_ENDPOINTS': {},
    'EXTERNAL_DRAW_WHITELIST': {},

    'MANGA_IDLE_MINUTES': 5,
    'MANGA_IDLE_ROUNDS': 5,

    'NAS_GAME_ROOT_PATH': '',
    'NAS_GAME_UPLOAD_PATH': '',
    'NAS_GAME_BASE_URL': '',
    'NAS_GAME_WHITELIST_GROUPS': [],  # NAS Galgame 功能白名单群号，如 ['123456789', '987654321']
    'NAS_GAME_SYNC_RECORDS_PATH': '',  # NAS 游戏同步服务记录文件路径（sync_records.json），为空则不读取同步记录

    'UNLOCK_CONTENT_LIMIT': False,  # 解锁内容限制（全局默认值，每群可通过 rg nolimit on/off 独立覆盖）

    'GROUP_CARD':True,
    'NG_CHECK_USER_NAME_HYPHEN': False,  # 检查用户名中的连字符

    'VERSION':'1.0',
    'DEBUG_LEVEL': 0,  # debug level, [0, 1, 2], 0 为关闭，等级越高debug信息越详细
}

driver = get_driver()
global_config = GlobalConfig.parse_obj(driver.config)
config_path = global_config.ng_config_path
config:Config = None # type: ignore
# 覆盖层模式（config/bots/<昵称>/<接入点>.yml）：该文件只写与主配置不同的键，
# 加载时并自主配置，保存时只回写这些键。None 表示单文件模式。
_overlay_keys: Optional[frozenset] = None

def get_config() ->Config:
    """获取config数据（为了能够reload建议使用此函数获取对象）"""
    return config


def get_persona_dir() -> Path:
    """已命名的接入点共用主配置旁的人格目录。"""
    if global_config.ng_persona_dir:
        return Path(global_config.ng_persona_dir)
    return Path(config_path).resolve().parent / "personas"


def _endpoint_nicknames() -> Tuple[str, ...]:
    names = global_config.ng_endpoint_nicknames
    if names is None:
        names = sorted(driver.config.nickname)
    return tuple(name.strip() for name in names if name and name.strip())


def _nickname_values(value: Optional[Union[str, List[str]]]) -> Tuple[str, ...]:
    names = (value,) if isinstance(value, str) else value or ()
    return tuple(str(name).strip() for name in names if str(name).strip())


def get_archive_nicknames() -> Tuple[str, ...]:
    return () if "nickname" in config.__fields_set__ else _endpoint_nicknames()


def get_archive_dir() -> Path:
    root = Path(config.NG_DATA_PATH)
    nicknames = get_archive_nicknames()
    return root / "archives" / nickname_directory(nicknames[0]) if nicknames else root


def _load_persona_presets(default_persona: str, nicknames: Tuple[str, ...]) -> Dict[str, PresetConfig]:
    persona_presets: Dict[str, PresetConfig] = {}
    for preset_key, persona_text in load_personas_from_directory(str(get_persona_dir())).items():
        persona_presets[preset_key] = PresetConfig(
            preset_key=preset_key,
            is_locked=False,
            is_default=False,
            is_only_private=False,
            bot_self_introl=persona_text,
        )
    candidates = [*nicknames, default_persona]
    selected = next((name for name in candidates if name in persona_presets), next(iter(persona_presets), ""))
    if selected:
        persona_presets[selected].is_default = True
    return persona_presets


def load_dynamic_persona_presets() -> Dict[str, PresetConfig]:
    """从人格目录动态加载 md/skill 人格。"""
    names = _nickname_values(config.nickname) if config and "nickname" in config.__fields_set__ else _endpoint_nicknames()
    return _load_persona_presets(config.DEFAULT_PERSONA if config else "", names)


def reload_dynamic_personas() -> int:
    """动态刷新配置文件同级 personas 子目录人格到全局 config.PRESETS。"""
    if not config:
        return 0
    persona_presets = load_dynamic_persona_presets()
    config.PRESETS.clear()
    for preset_key, preset in persona_presets.items():
        config.PRESETS[preset_key] = preset
    if not config.PRESETS:
        config.PRESETS["default"] = PresetConfig(
            preset_key="default",
            is_locked=False,
            is_default=True,
            is_only_private=False,
            bot_self_introl="你是一个自然参与群聊的聊天助手。回复要简短、直接、像真实人类一样。",
        )
    return len(persona_presets)

def _load_config_obj_from_file()->Config:
    """从配置文件加载Config对象"""
    global _overlay_keys
    # 读取配置文件
    with open(config_path, 'r', encoding='utf-8') as f:
        try:
            config_obj_from_file:Dict = yaml.safe_load(f) or {}
            # 覆盖层模式：接入点文件只写与主配置不同的键，先并自主配置再走后续兼容与默认值回填
            base_config_path = (global_config.ng_base_config_path or "").strip()
            if base_config_path and Path(base_config_path).resolve() != Path(config_path).resolve():
                overlay_keys = set(config_obj_from_file)
                if overlay_keys.intersection(("CONTEXT_SUMMARY_ENABLED", "CONTEXT_SUMMARY_TARGET_CHARS")):
                    overlay_keys.add("CONTEXT_SUMMARY")
                _overlay_keys = frozenset(overlay_keys)
                with open(base_config_path, 'r', encoding='utf-8') as bf:
                    base_obj = yaml.safe_load(bf) or {}
                base_obj.update(config_obj_from_file)
                config_obj_from_file = base_obj
            else:
                _overlay_keys = None
            if global_config.ng_shared_nas:
                config_obj_from_file.update(global_config.ng_shared_nas)
            # 兼容旧扁平字段；混用时以新节中明确填写的值为准。
            legacy_summary = {
                field: config_obj_from_file[legacy]
                for field, legacy in (
                    ("enabled", "CONTEXT_SUMMARY_ENABLED"),
                    ("target_chars", "CONTEXT_SUMMARY_TARGET_CHARS"),
                )
                if legacy in config_obj_from_file
            }
            if legacy_summary:
                summary_section = config_obj_from_file.setdefault("CONTEXT_SUMMARY", {})
                if isinstance(summary_section, dict):
                    for field, value in legacy_summary.items():
                        summary_section.setdefault(field, value)

            for k in CONFIG_TEMPLATE.keys():
                if not k in config_obj_from_file.keys():
                    config_obj_from_file[k] = CONFIG_TEMPLATE[k]
                    if k not in _LEGACY_FIELDS or not config_obj_from_file.get("OPENAI_PROFILES"):
                        logger.info(f"Naturel GPT 配置文件缺少 {k} 项，将使用默认值")

            if global_config.ng_endpoint_data_dir:
                data_dir = Path(global_config.ng_endpoint_data_dir)
                config_obj_from_file["NG_DATA_PATH"] = str(data_dir)
                config_obj_from_file["NG_LOG_PATH"] = str(data_dir / "logs")

            # PRESETS 只在运行时承载由文件加载的人格。
            names = (_nickname_values(config_obj_from_file["nickname"])
                     if "nickname" in config_obj_from_file else _endpoint_nicknames())
            config_obj_from_file["PRESETS"] = _load_persona_presets(config_obj_from_file["DEFAULT_PERSONA"], names)
            if not config_obj_from_file["PRESETS"]:
                config_obj_from_file["PRESETS"]["default"] = {
                    "preset_key": "default",
                    "is_locked": False,
                    "is_default": True,
                    "is_only_private": False,
                    "bot_self_introl": "你是一个自然参与群聊的聊天助手。回复要简短、直接、像真实人类一样。",
                }

            # 向后兼容：如果没有 OPENAI_PROFILES，从旧格式扁平键自动创建 main profile，
            # 并用 default 指针指向它（指针形态取代了过去名叫 default 的独立配置）
            if not config_obj_from_file.get("OPENAI_PROFILES"):
                config_obj_from_file["OPENAI_PROFILES"] = {
                    Config.DEFAULT_PROFILE_KEY: "main",
                    "main": {
                        "api_keys": config_obj_from_file.get("OPENAI_API_KEYS", []),
                        "base_url": config_obj_from_file.get("OPENAI_BASE_URL", ""),
                        "proxy": config_obj_from_file.get("OPENAI_PROXY_SERVER", ""),
                        "timeout": config_obj_from_file.get("OPENAI_TIMEOUT", 60),
                        "model": config_obj_from_file.get("CHAT_MODEL", ""),
                        "model_mini": config_obj_from_file.get("CHAT_MODEL_MINI", ""),
                        "temperature": config_obj_from_file.get("CHAT_TEMPERATURE"),
                        "top_p": config_obj_from_file.get("CHAT_TOP_P"),
                        "max_tokens": config_obj_from_file.get("REPLY_MAX_TOKENS", 4096),
                        "max_summary_tokens": config_obj_from_file.get("CHAT_MAX_SUMMARY_TOKENS", 800),
                        "frequency_penalty": config_obj_from_file.get("CHAT_FREQUENCY_PENALTY"),
                        "presence_penalty": config_obj_from_file.get("CHAT_PRESENCE_PENALTY"),
                        "extra_prompt": "",
                        # 视觉工具：纯文本主模型可委托视觉模型理解图片（仅文档化默认值，读取处用 .get 兜底）
                        "model_vision": "deepseek-flash",
                        # 关闭思考：true 时响应规则注入 /no_think 指令（仅文档化默认值，读取处用 .get 兜底）
                        "no_think": False,
                        # 中文内部推理提示：true 时要求分析、推理和自我检查全程使用中文
                        "chinese_reasoning": False,
                        # 跨轮历史携带 reasoning_content：true 时持久化历史中的思考字段随请求发送
                        #（仅文档化默认值，读取处用 .get 兜底；provider 400 拒绝时自动剥离重试一次）
                        "keep_reasoning": False,
                        # 思考泄漏重试：true 时「没回 reasoning_content 且正文超过阈值」判定为思考混入正文，
                        # 丢弃本轮文本原样重发一次，重试结果不做额外处理
                        # （仅文档化默认值，读取处用 .get 兜底；阈值默认 100 字，可用 think_leak_retry_chars 覆盖）
                        "think_leak_retry": False,
                        "think_leak_retry_chars": 100,
                    },
                    "kimi": {
                        "api_keys": config_obj_from_file.get("OPENAI_API_KEYS", []),
                        "base_url": "https://api.moonshot.cn/v1",
                        "proxy": "",
                        "timeout": 120,
                        "model": "kimi-k2.5",
                        "model_mini": "kimi-k2.5",
                        "temperature": 0.4,
                        "top_p": 0.95,
                        "max_tokens": 4096,
                        "max_summary_tokens": 800,
                        "frequency_penalty": 0.0,
                        "presence_penalty": 0.0,
                        "extra_prompt": (
                            "工具调用要果断，只要用户需求可能涉及搜索、资料查询或图片创作，立刻调用对应工具，不要犹豫或先文字试探。\n"
                            "不要复述用户的话，不要重复自己已经表达过的观点，每句话只出现一次。\n"
                            "减少推理和分析过程，直接输出结论和最终回答，不要展示思考步骤。"
                        ),
                        # kimi 系经聚合网关常把思考并进正文（不回 reasoning_content），默认开启泄漏重试
                        "think_leak_retry": True,
                        "think_leak_retry_chars": 100,
                    },
                }
                config_obj_from_file["OPENAI_ACTIVE_PROFILE"] = ""  # 默认由 default 指针决定，旧字段留空
        except Exception as e:
            logger.error(f"Naturel GPT 配置文件读取失败，请检查配置文件填写是否符合yml文件格式规范，错误信息：{e}")
            raise e

        config_obj = Config.parse_obj(config_obj_from_file)
    return config_obj

# 旧格式兼容字段，有 OPENAI_PROFILES 时不需要写入 YAML
_LEGACY_FIELDS = {
    "OPENAI_API_KEYS", "OPENAI_TIMEOUT", "OPENAI_PROXY_SERVER", "OPENAI_BASE_URL",
    "CHAT_MODEL", "CHAT_MODEL_MINI", "CHAT_TOP_P", "CHAT_TEMPERATURE",
    "CHAT_PRESENCE_PENALTY", "CHAT_FREQUENCY_PENALTY",
    "CHAT_MAX_SUMMARY_TOKENS", "REPLY_MAX_TOKENS",
}


def save_config():
    # 检查数据文件夹目录、日志目录是否存在 不存在则创建
    Path(config.NG_DATA_PATH).parent.mkdir(parents=True, exist_ok=True)
    Path(config.NG_LOG_PATH).parent.mkdir(parents=True, exist_ok=True)
    get_persona_dir().mkdir(parents=True, exist_ok=True)

    # 保存配置文件（有 OPENAI_PROFILES 时剔除旧格式兼容字段）
    config_dict = config.dict()
    if "nickname" not in config.__fields_set__:
        config_dict.pop("nickname", None)
    config_dict["PRESETS"] = {}
    if config_dict.get("OPENAI_PROFILES"):
        for field in _LEGACY_FIELDS:
            config_dict.pop(field, None)
    if _overlay_keys is not None:
        # 覆盖层模式：只回写接入点自己声明过的键，主配置的键不落到覆盖层文件
        config_dict = {k: v for k, v in config_dict.items() if k in _overlay_keys}
    path = Path(config_path)
    file = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    tmp_path = Path(file.name)
    try:
        with file:
            if _overlay_keys is not None:
                file.write("# 接入点覆盖层：只写与主配置不同的键，未写的键自动共用主配置\n")
            yaml.dump(config_dict, file, allow_unicode=True, sort_keys=False)
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)

def load_config_from_file_then_save():
    """加载配置文件，然后保存回文件"""
    global config
    config = _load_config_obj_from_file()
    if "nickname" in config.__fields_set__:
        driver.config.nickname = set(_nickname_values(config.nickname))

    save_config()
    logger.info('Naturel GPT 配置文件加载成功')

def reload_config():
    """重载配置文件"""
    global config
    assert(config)

    config_tmp = _load_config_obj_from_file()
    # 直接替换整个 config 对象，避免 setattr 逐字段覆盖丢失新字段
    config = config_tmp
    logger.info(f'Naturel GPT 配置文件重载成功! ver:{config.VERSION}')

# 检查config文件夹是否存在 不存在则创建
if not Path("config").exists():
    Path("config").mkdir()

if global_config.ng_dev_mode:  # 开发模式下不读取原配置文件，直接使用模板覆盖原配置文件
    with open(config_path, 'w', encoding='utf-8') as f:
        yaml.dump(CONFIG_TEMPLATE, f, allow_unicode=True)
else:
    # 检查配置文件是否存在 不存在则创建
    if not Path(config_path).exists():
        with open(config_path, 'w', encoding='utf-8') as f:
            yaml.dump(CONFIG_TEMPLATE, f, allow_unicode=True)
            logger.info('Naturel GPT 配置文件创建成功')

# 加载配置文件
load_config_from_file_then_save()
