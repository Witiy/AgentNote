"""Small wire types. Keep v0.2 message field order and omit new absent fields on retries."""

import re
from typing import Annotated, Literal

import prefs
from pydantic import UUID4, BaseModel, ConfigDict, Field, StringConstraints, model_validator

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Project = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Session = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{16,80}$")]
Flag = Annotated[bool, Field(strict=True)]
Timestamp = Annotated[int, Field(strict=True, ge=0, lt=2**53)]
PermissionMode = Literal["readonly", "inherit"]
KeyID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{24}$")]
Proof = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Source = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
ModelID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")]
Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
MAX_TEXT = 120_000


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Message(Strict):
    id: UUID4
    kind: Literal["notify", "ask"]
    source: Source
    title: Short
    body: Text
    options: list[Short] = Field(default_factory=list, max_length=6)
    ttl_seconds: int = Field(default=3600, ge=60, le=86400, strict=True)
    category: prefs.Category | None = None
    project: Project | None = None
    session: Session | None = None
    can_reply: Flag | None = None
    full_text: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT)
    truncated: Flag | None = None
    chunks: int | None = Field(default=None, ge=1, le=64, strict=True)
    job_id: UUID4 | None = None
    permission_mode: PermissionMode = "readonly"
    key_id: KeyID | None = None
    prompt_allowed: Flag | None = None
    desktop_prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    prompt_truncated: Flag | None = None

    @model_validator(mode="after")
    def validate_message(self):
        if len(self.options) != len(set(self.options)) or (self.kind == "notify" and self.options):
            raise ValueError("选项不合法")
        if (self.category or self.kind) == "ask" and self.kind != "ask":
            raise ValueError("类型不一致")
        if self.kind == "ask" and self.category not in ("ask", None):
            raise ValueError("类型不一致")
        if self.chunks and self.full_text is not None:
            raise ValueError("不支持同时传送分片和全文")
        if self.permission_mode == "inherit" and not (
            self.can_reply and (self.full_text or self.chunks) and self.key_id
        ):
            raise ValueError("继承权限需要可回复的正文及项目验证码标识")
        if self.permission_mode != "inherit" and "key_id" in self.model_fields_set:
            raise ValueError("只读消息不接收验证码标识")
        if {"prompt_allowed", "desktop_prompt", "prompt_truncated"} & self.model_fields_set:
            if self.category != "stop" or self.job_id or not self.session or not self.project:
                raise ValueError("仅桌面端有项目和会话的回合可上报输入设置")
            if self.desktop_prompt is not None and not (
                self.prompt_allowed
                and (self.full_text or self.chunks)
                and self.desktop_prompt.strip()
            ):
                raise ValueError("同步电脑输入需要本机授权和回答正文")
            if self.prompt_truncated is not None and not self.desktop_prompt:
                raise ValueError("截断标记需要输入正文")
        if self.full_text or self.chunks or self.job_id or self.can_reply:
            if self.category != "stop" or not self.session or not self.project:
                raise ValueError("仅有确切来源的最终答复可关联会话")
        return self


class Reply(Strict):
    answer: Text


class Followup(Strict):
    model: ModelID | None = None
    effort: Effort | None = None
    action: Literal["continue", "steer"]
    id: UUID4
    running_id: UUID4 | None = None
    retry_of: UUID4 | None = None
    continue_after: UUID4 | None = None
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    permission_mode: PermissionMode = "readonly"
    proof: Proof | None = None

    @model_validator(mode="after")
    def validate_permission(self):
        if self.effort and not self.model:
            raise ValueError("选择推理强度前请选择模型")
        if self.model and self.action != "continue":
            raise ValueError("补充消息不能切换模型")
        if self.continue_after and (
            self.action != "continue"
            or self.continue_after == self.id
            or self.retry_of
            or self.running_id
        ):
            raise ValueError("继续对话需要独立的新消息编号")
        if self.retry_of and (self.action != "continue" or self.retry_of == self.id):
            raise ValueError("仅允许以新编号重试未提交的追问")
        if self.permission_mode == "inherit" and not self.proof:
            raise ValueError("继承权限的消息需要验证签名")
        if self.permission_mode != "inherit" and "proof" in self.model_fields_set:
            raise ValueError("只读追问不接收签名")
        return self


class Chunk(Strict):
    action: Literal["chunk"]
    id: UUID4
    index: int = Field(ge=0, lt=64, strict=True)
    text: str = Field(min_length=1, max_length=6000)
    project: Project | None = None


MEDIA_BYTES = 8 * 1024 * 1024
MEDIA_CHUNK = 23 * 1024  # Fits the original JSON body cap after base64.


class MediaRequest(Strict):
    mid: UUID4
    ref: str = Field(min_length=1, max_length=1024)


class MediaTicketID(Strict):
    id: UUID4


class ApprovalRequest(Strict):
    live: Flag = False
    reject: Literal["decline", "cancel"] = "decline"
    prefix: list[str] | None = Field(default=None, min_length=1, max_length=64)
    action: Literal["approval_request"]
    id: UUID4
    source: Source
    project: Project
    session: Session
    key_id: KeyID
    tool: Literal["Bash", "apply_patch"]
    command: str = Field(min_length=1, max_length=6000)
    reason: str = Field(max_length=500)

    @model_validator(mode="after")
    def visible(self):
        if self.prefix is not None and (
            not self.live
            or self.tool != "Bash"
            or sum(map(len, self.prefix)) > 2000
            or any(not arg.strip() or not arg.isprintable() for arg in self.prefix)
        ):
            raise ValueError("无效的命令前缀")
        if not self.command.strip() or any(
            not ch.isprintable() and ch not in "\n\t" for ch in self.command + self.reason
        ):
            raise ValueError("操作文字无法完整显示，请在电脑核对")
        return self


class ApprovalPoll(Strict):
    action: Literal["approval_poll"]
    id: UUID4
    source: Source


class ApprovalClose(Strict):
    action: Literal["approval_close"]
    id: UUID4
    source: Source
    handled: Flag


class ApprovalDecision(Strict):
    action: Literal["approval_decide"]
    id: UUID4
    decision: Literal["allow", "deny", "prefix"]
    proof: Proof


class MediaClaim(Strict):
    source: Source


class MediaRevoke(MediaClaim):
    project: Project


class MediaUpload(Strict):
    id: UUID4
    index: int = Field(ge=0, le=MEDIA_BYTES // MEDIA_CHUNK, strict=True)
    size: int = Field(gt=0, le=MEDIA_BYTES, strict=True)
    data: str = Field(min_length=1, max_length=4 * ((MEDIA_CHUNK + 2) // 3))


class MediaError(Strict):
    id: UUID4
    error: Literal["denied", "unavailable", "format", "size", "transfer"]


class CreateModel(Strict):
    model: ModelID
    efforts: list[Effort] = Field(max_length=8)


class QuotaWindow(Strict):
    remaining: int = Field(strict=True, ge=0, le=100)
    minutes: int | None = Field(None, strict=True, gt=0, le=525600)
    reset: int | None = Field(None, strict=True, gt=0, le=9999999999)


class CodexQuota(Strict):
    kind: Literal["chatgpt", "apiKey", "signedOut", "unknown"]
    sampled: Timestamp
    initial: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9]$")] | None = None
    plan: (
        Literal["free", "go", "plus", "pro", "prolite", "team", "business", "enterprise", "edu"]
        | None
    ) = None
    primary: QuotaWindow | None = None
    secondary: QuotaWindow | None = None


class Presence(Strict):
    quota: CodexQuota | None = None
    version: (
        Annotated[str, StringConstraints(pattern=r"^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}$")] | None
    ) = None
    models: list[CreateModel] = Field(max_length=32, default_factory=list)
    source: Source
    node: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{12}$")]
    daemon: Flag
    sessions: dict[Session, Literal["loaded", "saved", "manual", "unknown"]] = Field(max_length=100)


class Claim(Strict):
    source: Source | None = None
    model_node: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{12}$")] | None = None
    action: Literal["claim"]
    sessions: list[Session] = Field(max_length=100)
    running_id: UUID4 | None = None
    presence: Presence | None = None

    @model_validator(mode="after")
    def check_claim(self):
        if not self.sessions and not self.presence:
            raise ValueError("缺少会话")
        if self.running_id and self.presence:
            raise ValueError("仅普通轮询可上报在线状态")
        return self


class Receipt(Strict):
    action: Literal["receipt"]
    id: UUID4
    status: Literal["running", "failed", "completed"]
    error: str | None = Field(default=None, max_length=160)
    steerable: Flag = False
    not_submitted: Flag = False
    terminal: Flag = False
    verified_start: Flag = False

    @model_validator(mode="after")
    def check_failure(self):
        if self.verified_start and self.status != "running":
            raise ValueError("仅运行回执能核对已启动的任务")
        if self.terminal and (self.status != "failed" or self.not_submitted or self.steerable):
            raise ValueError("仅已提交的失败回执可以确认原回合结束")
        if self.not_submitted and (self.status != "failed" or self.steerable):
            raise ValueError("仅失败回执可标明尚未提交")
        return self


class RunStep(Strict):
    kind: Literal["commentary", "tool"]
    text: str = Field(min_length=1, max_length=180)

    @model_validator(mode="after")
    def public_only(self):
        if re.search(
            r"(?i)(?:anf_|anp_|an_(?:phone|agent|invite|pair)_|sk-)[\w-]{12,}"
            r"|(?<![a-z])(?:password|bearer|api[-_ ]?key|secret|token)(?![a-z])"
            r"|密钥|密码|令牌|验证码|配对码|[a-z0-9_-]{30,}",
            self.text,
        ):
            raise ValueError("运行过程包含可能的敏感内容")
        if (
            not self.text.strip()
            or not self.text.isprintable()
            or any(p in self.text for p in ("/", "\\", chr(96), "<", ">"))
        ):
            raise ValueError("仅接受简短的公开运行过程")
        if self.kind == "tool" and self.text not in (
            "执行命令",
            "处理文件更改",
            "调用工具",
            "检索网页",
            "查看图片",
            "生成图片",
        ):
            raise ValueError("未知工具类别")
        return self


class InterruptTarget(Strict):
    kind: Literal["reply", "desktop"]
    id: UUID4
    session: Session
    project: Project
    key_id: KeyID
    ticket: UUID4


class InterruptPoll(Strict):
    action: Literal["interrupt_poll"]
    source: Source
    tasks: list[InterruptTarget] = Field(min_length=1, max_length=32)


class InterruptRequest(Strict):
    action: Literal["interrupt"]
    ticket: UUID4
    id: UUID4
    proof: Proof


class InterruptConsume(Strict):
    action: Literal["interrupt_consume"]
    source: Source
    ticket: UUID4
    id: UUID4


class InterruptResult(InterruptConsume):
    action: Literal["interrupt_result"]
    status: Literal["interrupted", "failed", "unknown"]


class DesktopLink(Strict):
    permission_mode: Literal["inherit"]
    key_id: KeyID
    steerable: Flag


class TrackedTask(Strict):
    desktop_link: DesktopLink | None = None
    kind: Literal["reply", "desktop"]
    id: UUID4
    session: Session
    project: Project
    state: Literal["running", "approval"] | None = None
    progress: list[RunStep] | None = Field(default=None, min_length=1, max_length=12)


class Heartbeat(Strict):
    action: Literal["heartbeat"]
    source: Source
    tasks: list[TrackedTask] = Field(min_length=1, max_length=100)
    probe: Flag = False
    progress_only: Flag = False

    @model_validator(mode="after")
    def unique(self):
        if len({item.id for item in self.tasks}) != len(self.tasks):
            raise ValueError("请勿重复提交任务")
        if any(
            "desktop_link" in item.model_fields_set
            and (
                not item.desktop_link or item.kind != "desktop" or self.probe or self.progress_only
            )
            for item in self.tasks
        ):
            raise ValueError("只有电脑端常规心跳可更新追加权限")
        if self.probe and (self.progress_only or any(item.progress for item in self.tasks)):
            raise ValueError("只读核对不能上报运行过程")
        if self.progress_only and any(not item.progress or item.state for item in self.tasks):
            raise ValueError("单独上报运行过程不能更改任务状态")
        return self


class ProgressOff(Strict):
    action: Literal["progress_off"]
    project: Project
    source: Source


class Policy(Strict):
    action: Literal["policy"]
    source: Source | None = None
    project: Project
    job_id: UUID4 | None = None


class Activity(Strict):
    action: Literal["activity"]
    id: UUID4
    project: Project
    session: Session
    source: Source
    prompt_allowed: Flag
    state: Literal["running", "interrupted"]
    started_at: int | None = Field(default=None, ge=0, lt=2**53, strict=True)
    desktop_prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    prompt_truncated: Flag | None = None

    @model_validator(mode="after")
    def validate_input(self):
        if self.desktop_prompt is not None and not (
            self.state == "running" and self.prompt_allowed and self.desktop_prompt.strip()
        ):
            raise ValueError("同步电脑输入需要本机授权和运行中的回合")
        if self.prompt_truncated is not None and not self.desktop_prompt:
            raise ValueError("截断标记需要输入正文")
        return self


class Organize(Strict):
    action: Literal["organize"]
    id: UUID4
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=48)] | None = None
    pinned: Flag | None = None
    project_pinned: Flag | None = None
    prompt_sync: Flag | None = None

    @model_validator(mode="after")
    def one_change(self):
        fields = self.model_fields_set - {"id", "action"}
        if len(fields) != 1 or getattr(self, next(iter(fields))) is None:
            raise ValueError("每次仅更新一项")
        if self.title and not self.title.isprintable():
            raise ValueError("对话标题需要可打印字符")
        return self


class Rule(Strict):
    project: Project
    sync: Flag = True
    reply: Flag = True
    levels: dict[prefs.Category, prefs.Level] = Field(default_factory=dict)


class Mobile(Strict):
    revision: int = Field(default=0, ge=0, lt=2**53, strict=True)
    sync: Flag = True
    reply: Flag = True
    expanded: Flag = False
    retention: Literal[1, 7, 30] = 7
    preview: Literal["generic", "title", "summary"] = "generic"
    rules: list[Rule] = Field(default_factory=list, max_length=60)

    @model_validator(mode="after")
    def unique_rules(self):
        if len(set(r.project for r in self.rules)) != len(self.rules):
            raise ValueError("项目名称重复")
        return self

    def rule(self, project):
        return next((r for r in self.rules if r.project == project), None)

    def allowed(self, project):
        rule = self.rule(project)
        return {
            "sync": self.sync and (not rule or rule.sync),
            "reply": self.sync and self.reply and (not rule or (rule.sync and rule.reply)),
        }

    def override(self, policy, project):
        rule = self.rule(project)
        if not rule or not rule.levels:
            return policy
        levels = policy.levels.model_copy(update=rule.levels)
        return policy.model_copy(update={"levels": levels})


class MobileUpdate(Mobile):
    action: Literal["mobile"]


class ReadAll(Strict):
    action: Literal["read_all"]
    archived: Flag = False


class Dismiss(Strict):
    action: Literal["dismiss"]
    id: UUID4


class Mark(Strict):
    action: Literal["mark"]
    id: UUID4
    read: Flag | None = None
    archived: Flag | None = None


class Endpoint(Strict):
    endpoint: str = Field(min_length=12, max_length=2048)


class PushReceipt(Endpoint):
    action: Literal["push_receipt"]
    id: UUID4
    state: Literal["received", "clicked"]


class DevicePush(Endpoint):
    action: Literal["device_push"]
    focus: Flag | None = None


Platform = Literal["iPhone", "iPad", "Windows", "macOS", "Linux", "Android", "浏览器"]


class PushDevices(Strict):
    action: Literal["push_devices"]
    endpoint: str | None = Field(default=None, min_length=12, max_length=2048)
    platform: Platform = "浏览器"
    keys: dict[str, str] | None = Field(default=None, max_length=2)


class Sub(Endpoint):
    platform: Platform = "浏览器"
    keys: dict[str, str] = Field(max_length=6)
    # Older clients send the full PushSubscription.toJSON() object.
    expiration_time: Timestamp | None = Field(default=None, alias="expirationTime", exclude=True)


# The phone may only select an existing scope and opaque records. Only the
# original Bridge can attest to the latest local turn and its permission mode.
Device = Annotated[str, StringConstraints(min_length=1, max_length=48)]


class HistoryProject(Strict):
    project: Project
    generation: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")] | None = None
    prompts: Flag


class HistoryClaim(Strict):
    live: Flag = False
    action: Literal["history_claim"]
    source: Source
    projects: list[HistoryProject] = Field(max_length=100)

    @model_validator(mode="after")
    def unique(self):
        if len({p.project for p in self.projects}) != len(self.projects):
            raise ValueError("项目名称重复")
        return self


class Candidate(Strict):
    id: UUID4
    session: Session
    updated: Timestamp
    title: str | None = Field(default=None, max_length=48)
    preview: str | None = Field(default=None, max_length=48)


class PastTurn(Strict):
    past_reply_id: UUID4 | None = None
    recover_id: UUID4 | None = None
    id: UUID4
    created_at: Timestamp
    full_text: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT)
    chunks: int | None = Field(default=None, ge=1, le=64, strict=True)
    desktop_prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    truncated: Flag = False
    prompt_truncated: Flag = False

    @model_validator(mode="after")
    def whole_or_parts(self):
        if self.past_reply_id and (self.recover_id or self.desktop_prompt is not None):
            raise ValueError("手机追问的历史关联只允许回答")
        if bool(self.chunks) == bool(self.full_text):
            raise ValueError("请提供回答正文或分段数")
        if self.prompt_truncated and not self.desktop_prompt:
            raise ValueError("截断标记需要输入正文")
        return self


class HistoryBatch(Strict):
    action: Literal["history_batch"]
    id: UUID4
    entries: list[Candidate] | None = Field(default=None, min_length=1, max_length=200)
    turns: list[PastTurn] | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def one_kind(self):
        if bool(self.entries) == bool(self.turns):
            raise ValueError("每批只能传输一种内容")
        return self


class HistoryPart(Strict):
    action: Literal["history_part"]
    id: UUID4
    mid: UUID4
    index: int = Field(ge=0, lt=64, strict=True)
    text: str = Field(min_length=1, max_length=6000)


class HistoryFinish(Strict):
    live_state: Literal["running", "approval"] | None = None
    action: Literal["history_finish"]
    id: UUID4
    status: Literal["completed", "failed"]
    error: str | None = Field(default=None, max_length=160)
    terminal: Flag = False

    @model_validator(mode="after")
    def check_terminal(self):
        if self.terminal and (self.status != "failed" or self.error != "not_completed"):
            raise ValueError("仅中断或失败的原回合可以确认结束")
        return self


class HistoryRequest(Strict):
    live: Flag = False
    action: Literal["history_request"]
    device: Device
    source: Source
    project: Project
    session: Session | None = None
    kind: Literal["discover", "sync", "recover", "connect"]
    recover_id: UUID4 | None = None
    latest_id: UUID4 | None = None
    prompts: Flag = False
    titles: Flag = False
    limit: Literal[0, 10, 30, 100] = 10
    from_ts: Timestamp | None = None
    to_ts: Timestamp | None = None

    @model_validator(mode="after")
    def valid_scope(self):
        if (self.kind != "discover") != bool(self.session):
            raise ValueError("同步需指定对话，查找只需指定项目")
        if (self.kind == "recover") != bool(self.recover_id):
            raise ValueError("找回回答需要原追问编号")
        if self.kind != "connect" and "live" in self.model_fields_set:
            raise ValueError("只有连接原会话可请求跟踪当前回合")
        if (self.kind == "connect") != bool(self.latest_id):
            raise ValueError("连接原会话需要当前显示的最新历史回答")
        if self.kind == "connect" and self.model_fields_set & {
            "limit",
            "prompts",
            "titles",
            "from_ts",
            "to_ts",
            "recover_id",
        }:
            raise ValueError("连接原会话不能同步内容或指定执行参数")
        if self.kind == "recover" and (
            self.prompts
            or self.from_ts is not None
            or self.to_ts is not None
            or "limit" in self.model_fields_set
        ):
            raise ValueError("只可找回当前追问的回答")
        if self.titles and self.kind != "discover":
            raise ValueError("只有查找对话时才能请求标题")
        if self.kind == "discover" and (self.from_ts is not None or self.to_ts is not None):
            raise ValueError("查找项目不使用时间范围")
        if self.from_ts is not None and self.to_ts is not None and self.to_ts <= self.from_ts:
            raise ValueError("时间范围无效")
        return self


class HistoryStatus(Strict):
    action: Literal["history_status"]
    id: UUID4


class HistoryConnect(Strict):
    live_id: UUID4 | None = None
    started_at: Timestamp | None = None
    state: Literal["running", "approval"] | None = None
    steerable: Flag | None = None
    action: Literal["history_connect"]
    id: UUID4
    source: Source
    latest_id: UUID4
    permission_mode: PermissionMode
    key_id: KeyID | None = None

    @model_validator(mode="after")
    def check_mode(self):
        if (self.permission_mode == "inherit") != bool(self.key_id):
            raise ValueError("项目验证标识与权限模式不符")
        fields = ("live_id", "started_at", "state", "steerable")
        if self.model_fields_set.intersection(fields) and (
            any(getattr(self, name) is None for name in fields)
            or self.live_id in (self.latest_id, self.id)
            or (self.steerable and self.permission_mode != "inherit")
        ):
            raise ValueError("当前回合信息或追加权限无效")
        return self


class HistoryConnectStatus(Strict):
    action: Literal["history_connect_status"]
    id: UUID4
    source: Source


class Storage(Strict):
    action: Literal["storage"]


class Erase(Strict):
    favorite_revision: Proof | None = None
    action: Literal["erase"]
    revision: Proof | None = None
    device: Device
    source: Source
    project: Project
    session: Session
    mode: Literal["selected", "all", "forget", "history", "delete"]
    ids: list[UUID4] | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def valid_selection(self):
        if self.favorite_revision and self.mode not in ("all", "delete"):
            raise ValueError("请核对收藏清理范围")
        if self.mode == "delete" and not self.revision:
            raise ValueError("请先核对对话")
        if (self.mode == "selected") != bool(self.ids):
            raise ValueError("请选择要清除的消息")
        if self.ids and len(set(self.ids)) != len(self.ids):
            raise ValueError("请勿重复选择")
        return self


# The phone selects an advertised grant. It never supplies a path, a session,
# a permission profile, an approval policy or arbitrary model configuration.
Epoch = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
CreateAccess = Literal["readonly", "workspace"]


class CreateProject(Strict):
    project: Project
    epoch: Epoch
    access: CreateAccess
    key_id: KeyID | None = None

    @model_validator(mode="after")
    def signed_workspace(self):
        if self.access == "workspace" and not self.key_id:
            raise ValueError("项目写入需要独立的项目签名")
        return self


class CreateClaim(Strict):
    action: Literal["create_claim"]
    source: Source
    projects: list[CreateProject] = Field(max_length=50)
    models: list[CreateModel] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique(self):
        if (
            len({p.project for p in self.projects}) != len(self.projects)
            or len({m.model for m in self.models}) != len(self.models)
            or any(len(set(m.efforts)) != len(m.efforts) for m in self.models)
        ):
            raise ValueError("请勿重复提交项目、模型或推理强度")
        return self


class ProjectTarget(Strict):
    device: Device
    source: Source
    project: Project


class TextSearch(Strict):
    action: Literal["find_text", "list_favorites"]
    query: Annotated[str, StringConstraints(strip_whitespace=True, max_length=96)] = ""
    offset: int = Field(default=0, ge=0, le=100_000, strict=True)
    device: Device | None = None
    source: Source | None = None
    project: Project | None = None
    session: Session | None = None
    days: Literal[1, 7, 30] | None = None


class FavoriteDetail(Strict):
    action: Literal["favorite_detail"]
    id: UUID4


class AddFavorite(Strict):
    action: Literal["add_favorite"]
    id: UUID4
    title: Short
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = ""


class EditFavorite(AddFavorite):
    action: Literal["edit_favorite"]
    revision: Epoch


class RemoveFavorite(Strict):
    action: Literal["remove_favorite"]
    id: UUID4
    revision: Epoch


class ReviewFavorites(ProjectTarget):
    action: Literal["review_favorites"]
    session: Session | None = None


class ReviewProject(ProjectTarget):
    action: Literal["review_project"]


class DeleteProject(ProjectTarget):
    favorite_revision: Proof | None = None
    action: Literal["delete_project"]
    revision: Proof


class ProjectPin(ProjectTarget):
    action: Literal["project_pin"]
    pinned: Flag


class CreateRequest(ProjectTarget):
    action: Literal["create"]
    id: UUID4
    epoch: Epoch
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    access: CreateAccess
    model: ModelID | None = None
    effort: Effort | None = None
    proof: Proof | None = None

    @model_validator(mode="after")
    def choice(self):
        if self.effort and not self.model:
            raise ValueError("选择推理强度前请选择模型")
        if self.access == "workspace" and not self.proof:
            raise ValueError("写入需要签名")
        return self


class CreateStatus(Strict):
    action: Literal["create_status"]
    id: UUID4


class CreateBind(Strict):
    action: Literal["create_bind"]
    id: UUID4
    source: Source
    epoch: Epoch
    session: Session


# Both encrypted directions use the original gateway's 32 KiB message limit.
# A single file (up to 8 MiB) is represented as base64 inside authenticated JSON.
FILE_CHUNK = 22 * 1024
FILE_LIMIT = 12 * 1024 * 1024 + 28
FilePeer = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
FileSize = Annotated[int, Field(strict=True, ge=29, le=FILE_LIMIT)]


class FileTicket(Strict):
    id: UUID4


class FileOpen(FileTicket):
    peer: FilePeer
    source: Source
    device: Device
    project: Project
    size: FileSize


class FilePeers(Strict):
    source: Source
    peers: list[FilePeer] = Field(min_length=1, max_length=512)


class FileIndex(FileTicket):
    index: int = Field(strict=True, ge=0, le=(FILE_LIMIT - 1) // FILE_CHUNK)


class FileBlock(FileIndex):
    size: FileSize
    data: str = Field(min_length=4, max_length=4 * ((FILE_CHUNK + 2) // 3))
