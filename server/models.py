"""Small wire types. Keep v0.2 message field order and omit new absent fields on retries."""

from typing import Annotated, Literal

import prefs
from pydantic import UUID4, BaseModel, ConfigDict, Field, StringConstraints, model_validator

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Project = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Session = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{16,80}$")]
Flag = Annotated[bool, Field(strict=True)]
PermissionMode = Literal["readonly", "inherit"]
KeyID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{24}$")]
Proof = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Source = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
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
    action: Literal["continue", "steer"]
    id: UUID4
    running_id: UUID4 | None = None
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    permission_mode: PermissionMode = "readonly"
    proof: Proof | None = None

    @model_validator(mode="after")
    def validate_permission(self):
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


class Claim(Strict):
    action: Literal["claim"]
    sessions: list[Session] = Field(min_length=1, max_length=100)
    running_id: UUID4 | None = None


class Receipt(Strict):
    action: Literal["receipt"]
    id: UUID4
    status: Literal["running", "failed", "completed"]
    error: str | None = Field(default=None, max_length=160)
    steerable: Flag = False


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


class Mark(Strict):
    action: Literal["mark"]
    id: UUID4
    read: Flag | None = None
    archived: Flag | None = None


class Endpoint(Strict):
    endpoint: str = Field(min_length=12, max_length=2048)


class Sub(Strict):
    endpoint: str = Field(min_length=12, max_length=2048)
    keys: dict[str, str] = Field(max_length=6)
