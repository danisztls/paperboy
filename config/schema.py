# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Pydantic validation of the full config file.

Any change that adds, removes, or renames a config key must be reflected here
so `--validate` stays in sync with what the code reads.
"""

import json
import logging
import pathlib
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic.functional_validators import AfterValidator, BeforeValidator

from config.values import parse_color, parse_period

log = logging.getLogger(__name__)


# --- Annotated constraint types ---


def _color_validator(v):
    result = parse_color(v)
    if v is not None and result is None:
        raise ValueError(f"invalid color {v!r} — expected '#RRGGBB'")
    return result


def _period_validator(v):
    if v is not None:
        try:
            parse_period(v)
        except ValueError, TypeError:
            raise ValueError(f"invalid value {v!r} — expected e.g. '30m', '6h', '1d', '1w'")
    return v


_Color = Annotated[int | None, BeforeValidator(_color_validator)]
_Period = Annotated[str | None, AfterValidator(_period_validator)]


# --- Model capability registry ---

Provider = Literal["deepseek", "gemini", "anthropic", "claude_cli"]
ReasoningLevel = Literal["off", "low", "medium", "high"]


def _load_models_registry() -> dict[str, dict[str, dict]]:
    path = pathlib.Path(__file__).resolve().parent.parent / "providers" / "llm" / "models.json"
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        log.warning("models.json not found at %s — model capability checks disabled", path)
        return {}


_MODELS_REGISTRY = _load_models_registry()


class ModelSpec(BaseModel):
    """Verbose model spec: {provider, name, reasoning?}.

    `reasoning` is plumbed through every LLM call; adapters translate the level
    to provider-specific dicts (effort / budget_tokens / thinking_budget).
    """

    model_config = ConfigDict(extra="forbid")
    provider: Provider
    name: str
    reasoning: ReasoningLevel | None = None

    @model_validator(mode="after")
    def _check_against_registry(self):
        provider_models = _MODELS_REGISTRY.get(self.provider, {})
        if not provider_models:
            return self
        entry = provider_models.get(self.name)
        if entry is None:
            log.warning(
                "Model %r is not in providers/llm/models.json under %r — "
                "capability checks skipped (add it if it's a known model)",
                self.name,
                self.provider,
            )
            return self
        if self.reasoning in ("low", "medium", "high") and not entry.get("thinking"):
            raise ValueError(
                f"model {self.provider}:{self.name} does not support thinking — "
                f"remove reasoning: {self.reasoning} or pick a thinking-capable model"
            )
        if entry.get("deprecated"):
            log.warning(
                "Model %s:%s is marked deprecated in providers/llm/models.json — "
                "still functional but should be replaced",
                self.provider,
                self.name,
            )
        return self


def resolve_model_specs(spec) -> list[ModelSpec]:
    """Return list of ModelSpec from a raw config value (single dict or list of dicts)."""
    if spec is None:
        return []
    raw = spec if isinstance(spec, list) else [spec]
    return [ModelSpec.model_validate(s) for s in raw if s is not None]


def _normalize_model_spec_list(v):
    if v is None or isinstance(v, list):
        return v
    return [v]


ModelSpecList = Annotated[list[ModelSpec] | None, BeforeValidator(_normalize_model_spec_list)]


# --- Global sections ---


class _GlobalDiscord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    color: _Color = None


class _Feeds(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_age_days: int = 7


class _Retention(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = 30  # 0 disables pruning


class _ApiKeys(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deepseek: str | None = None
    gemini: str | None = None
    anthropic: str | None = None
    # Optional: setting this opts into direct Anthropic API billing for the claude_cli
    # provider. Omit to reuse the existing Claude Code login (subscription OAuth).
    claude_cli: str | None = None


class _GlobalLLM(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: _ApiKeys | None = None


class _GlobalCurate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: ModelSpecList = None
    language: str | None = None


class _GlobalResearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: ModelSpecList = None
    instructions: str | None = None


class _GlobalSummarize(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: ModelSpecList = None
    languages: list[str] | None = None


# --- Scoped heuristic blocks (global / task / feed) ---


class _TextTransform(BaseModel):
    """Heuristic regex transforms applied to a single text field (`description`/`title`).

    A flat op-set (no chaining): at least one of `links` / `remove` / `extract` / `replace`.
    `links` maps a label to a regex whose match (group 1 if captured) is a URL lifted into
    the item's `meta["links"]`, read before the other ops run; `remove` is a raw regex (or
    list) `re.sub`'d out; `extract` keeps the match; `replace`/`with` is a plain `re.sub`.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    links: dict[str, str] | None = None
    remove: Any = None
    extract: str | None = None
    replace: str | None = None
    with_: str | None = Field(None, alias="with")

    @model_validator(mode="after")
    def _has_op(self):
        if not ({"links", "remove", "extract", "replace"} & self.model_fields_set):
            raise ValueError("no recognized operation key (links/remove/extract/replace)")
        return self

    @field_validator("links", "remove", "extract", "replace", mode="before")
    @classmethod
    def _valid_regex(cls, v):
        pats = list(v.values()) if isinstance(v, dict) else v if isinstance(v, list) else [v]
        for pat in pats:
            if isinstance(pat, str):
                try:
                    re.compile(pat)
                except re.error as exc:
                    raise ValueError(f"invalid regex {pat!r}: {exc}")
        return v


class _Ignore(BaseModel):
    """Omit a whole FIELD from the post."""

    model_config = ConfigDict(extra="forbid")
    image: bool | None = None
    description: bool | None = None


class _Skip(BaseModel):
    """Omit a whole ENTRY. `shorts`/`livestreams` self-gate to YouTube by URL."""

    model_config = ConfigDict(extra="forbid")
    shorts: bool | None = None
    livestreams: bool | None = None
    url_contains: str | list[str] | None = None


class _YouTube(BaseModel):
    """YouTube-feeds-only scope: reuses the `ignore`/`skip` vocabulary, applied only
    to feeds whose URL is a YouTube channel feed (see `is_youtube_feed_url`)."""

    model_config = ConfigDict(extra="forbid")
    ignore: _Ignore | None = None
    skip: _Skip | None = None


# --- Pull items ---


class _FeedDiscord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    color: _Color = None


class _Summarize(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: str | None = None
    instructions: str | None = None
    languages: list[str] | None = None


class _FeedCurate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skip: bool | None = None


_TagWord = Annotated[str, Field(pattern=r"^\S{1,32}$")]
# The inbox's tag group names: lowercase, starting with a letter.
_TagGroup = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,23}$")]


def _tags_up_to(most: int):
    """Inbox tags: a list (tags in no group) or a mapping of group to list, `most` tags in all."""

    def check(value):
        if (
            value
            and sum(len(v) for v in (value.values() if isinstance(value, dict) else [value])) > most
        ):
            raise ValueError(f"at most {most} tags in all")
        return value

    return Annotated[list[_TagWord] | dict[_TagGroup, list[_TagWord]] | None, AfterValidator(check)]


_InboxTone = Literal["info", "success", "warning", "error"]


class _InboxLevelSpec(BaseModel):
    """An inbox level of the task's own: the word shown, the tone that colors it, a Lucide icon."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=24)
    tone: _InboxTone | None = None
    icon: str | None = Field(default=None, pattern=r"^[a-z0-9-]{1,64}$")

    @model_validator(mode="after")
    def _named(self):
        if self.name is None and self.tone is None:
            raise ValueError("an inbox level needs a name or a tone")
        return self


# The inbox's level: a word (a tone's name takes that tone), or a name, tone and icon.
_InboxLevel = Annotated[str, Field(min_length=1, max_length=24)] | _InboxLevelSpec | None


class _FeedInbox(BaseModel):
    """Per-feed overrides of the task's inbox target, for that feed's items (digests ignore them)."""

    model_config = ConfigDict(extra="forbid")
    priority: int | None = Field(default=None, ge=1, le=5)
    level: _InboxLevel = None
    tags: _tags_up_to(8) = None


def _check_regex(value: str | None) -> str | None:
    if value is not None:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"invalid regex {value!r}: {exc}") from None
    return value


class _PullFeedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    url: str
    # regex: keep only entries whose URL matches (e.g. a sitemap's articles)
    match: Annotated[str | None, AfterValidator(_check_regex)] = None
    period: _Period = None  # overrides the task period for this feed only
    discord: _FeedDiscord = Field(default_factory=_FeedDiscord)
    inbox: _FeedInbox | None = None
    ignore: _Ignore | None = None
    skip: _Skip | None = None
    description: _TextTransform | None = None
    title: _TextTransform | None = None
    youtube: _YouTube | None = None
    summarize: bool | _Summarize | None = None
    curate: _FeedCurate | None = None


class _PullYouTubeItem(BaseModel):
    """Sugar over `feed`: a YouTube channel by `channel_id` (the feed URL is built in
    `get_feeds`). Full feed parity (ignore/skip/description/title/summarize/curate);
    the entry is itself a YouTube feed, so its `ignore`/`skip` apply directly and the
    global `youtube:` scope merges in — no nested `youtube:` block needed."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    channel_id: str
    period: _Period = None  # overrides the task period for this feed only
    discord: _FeedDiscord = Field(default_factory=_FeedDiscord)
    inbox: _FeedInbox | None = None
    ignore: _Ignore | None = None
    skip: _Skip | None = None
    description: _TextTransform | None = None
    title: _TextTransform | None = None
    summarize: bool | _Summarize | None = None
    curate: _FeedCurate | None = None


class _PullHackerNewsItem(BaseModel):
    """Sugar over `feed`: Hacker News stories with at least `points` votes, read from the
    Algolia HN Search API (the URL is built in `get_feeds`). Full feed parity, like `youtube`."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    points: int = Field(default=20, ge=1)
    period: _Period = None  # overrides the task period for this feed only
    discord: _FeedDiscord = Field(default_factory=_FeedDiscord)
    inbox: _FeedInbox | None = None
    ignore: _Ignore | None = None
    skip: _Skip | None = None
    description: _TextTransform | None = None
    title: _TextTransform | None = None
    summarize: bool | _Summarize | None = None
    curate: _FeedCurate | None = None


class _PullResearchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str
    model: ModelSpec | None = None
    instructions: str | None = None
    # Agent-loop limits (termination guarantees, not cost tracking).
    max_steps: int = 6
    max_searches: int = 3
    max_reads: int = 6
    max_results: int = 8  # search results pulled per query
    read_top: int = 5  # passages extracted per read


class _PullRealestateItem(BaseModel):
    model_config = ConfigDict(extra="allow")  # provider-specific keys are allowed
    url: str
    max_items: int | None = None
    exclude_neighborhoods: list[str] | None = None


class _PullWeatherItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    latitude: float
    longitude: float
    location_name: str
    timezone: str
    uv_warn_threshold: int = 6
    forecast_days: int = 7
    kind: Literal["smart"] | None = None


class _PullFinanceReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stocks: list[str]


class _PullFinanceMonitorRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticker: str
    delta: float | None = Field(default=None, gt=0)  # move since the previous tick
    day_delta: float | None = Field(default=None, gt=0)  # move since the session's open
    price: tuple[float, float] | None = None
    exchange: Literal["us_equity", "b3", "fx", "crypto"] | None = None

    @model_validator(mode="after")
    def _something_to_watch(self):
        if self.delta is None and self.day_delta is None and self.price is None:
            raise ValueError("a monitor rule needs at least one of delta, day_delta, price")
        return self


class _PullFinanceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report: _PullFinanceReport | None = None
    monitor: list[_PullFinanceMonitorRule] | None = None
    macro: list[Literal["br", "us"]] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _exactly_one(self):
        present = [k for k in ("report", "monitor", "macro") if k in self.model_fields_set]
        if len(present) != 1:
            raise ValueError(
                "finance pull item must have exactly one key: 'report', 'monitor' or 'macro'"
            )
        return self


class _PullReleaseItem(BaseModel):
    """A GitHub repo's releases, for a releases task."""

    model_config = ConfigDict(extra="forbid")
    repo: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    name: str | None = None
    prereleases: bool = False
    match: str | None = None  # regex a tag must match
    context: str | None = None  # how the reader uses it: what urgency and summaries weigh against
    instructions: str | None = None  # extra guidance for this repo's digest summary
    inbox: _FeedInbox | None = None  # tags for this repo's messages; priority/level for its digest

    @field_validator("match")
    @classmethod
    def _valid_match(cls, v):
        if v is not None:
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(f"invalid regex {v!r}: {exc}")
        return v


class _TaskReleases(BaseModel):
    """A releases task's digest cadence and urgent-alert criteria."""

    model_config = ConfigDict(extra="forbid")
    digest: _Period = None
    urgent: bool | str = True
    instructions: str | None = None


_PULL_KINDS = (
    "feed",
    "youtube",
    "hackernews",
    "research",
    "realestate",
    "weather",
    "finance",
    "release",
)


class _PullItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feed: _PullFeedItem | None = None
    youtube: _PullYouTubeItem | None = None
    hackernews: _PullHackerNewsItem | None = None
    research: _PullResearchItem | None = None
    realestate: _PullRealestateItem | None = None
    weather: _PullWeatherItem | None = None
    finance: _PullFinanceItem | None = None
    release: _PullReleaseItem | None = None

    @model_validator(mode="after")
    def _exactly_one(self):
        present = [k for k in _PULL_KINDS if k in self.model_fields_set]
        if len(present) != 1:
            raise ValueError(
                "each pull item must have exactly one key: "
                + ", ".join(f"'{k}'" for k in _PULL_KINDS)
            )
        return self


# --- Push items ---


class _PushDiscordItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    webhook: str
    color: _Color = None
    format: Literal["embed", "markdown"] | None = None
    wrap: bool = True


_INBOX_CHANNEL = r"^[a-z0-9][a-z0-9_-]{0,63}$"


class _PushInboxItem(BaseModel):
    """A notification inbox's publish API. url and token fall back to the global
    `inbox` block, then INBOX_URL / INBOX_TOKEN."""

    model_config = ConfigDict(extra="forbid")
    channel: str = Field(pattern=_INBOX_CHANNEL)
    url: str | None = None
    token: str | None = None
    priority: int | None = Field(default=None, ge=1, le=5)
    level: _InboxLevel = None
    tags: _tags_up_to(9) = None


class _GlobalInbox(BaseModel):
    """Defaults for every task's inbox target, and the channel paperboy reports its own errors to."""

    model_config = ConfigDict(extra="forbid")
    url: str | None = None
    token: str | None = None
    ops_channel: str | None = Field(default=None, pattern=_INBOX_CHANNEL)


class _GlobalFred(BaseModel):
    """The St. Louis Fed's FRED API, for the finance `macro: [us]` report."""

    model_config = ConfigDict(extra="forbid")
    api_key: str | None = None


class _PushItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    discord: _PushDiscordItem | None = None
    file: str | None = None
    inbox: _PushInboxItem | None = None

    @field_validator("file")
    @classmethod
    def _validate_file_ext(cls, v):
        if v is None:
            return v
        ext = pathlib.Path(v).suffix.lower()
        if ext not in {".md", ".jsonl"}:
            raise ValueError(f"file push target must end in .md or .jsonl (got {v!r})")
        return v

    @model_validator(mode="after")
    def _has_target(self):
        if not self.model_fields_set:
            raise ValueError(
                "each push item must have a target key (e.g. 'discord', 'file', 'inbox')"
            )
        return self


# --- Tasks ---


class _CurateCorroborate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    max_steps: int | None = None
    max_searches: int | None = None
    max_results: int | None = None


class _TaskCurate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    criteria: str
    model: ModelSpec | None = None
    language: str | None = None
    instructions: str | None = None
    explain: bool | None = None
    corroborate: _CurateCorroborate | None = None


class _Task(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    pretty_name: str | None = Field(default=None, min_length=1)
    kind: Literal["digest", "realestate", "weather", "finance"] | None = None
    period: _Period = None
    pull: list[_PullItem]
    push: list[_PushItem]
    ignore: _Ignore | None = None
    skip: _Skip | None = None
    description: _TextTransform | None = None
    title: _TextTransform | None = None
    youtube: _YouTube | None = None
    curate: _TaskCurate | None = None
    summarize: bool | _Summarize | None = None
    releases: _TaskReleases | None = None

    @model_validator(mode="after")
    def _check_task(self):
        if self.kind == "digest" and any(
            (feed := item.feed or item.youtube or item.hackernews) is not None
            and feed.period is not None
            for item in self.pull
        ):
            raise ValueError("digest tasks do not support per-feed period — set period on the task")
        has_research_pull = any(item.research is not None for item in self.pull)
        # youtube and hackernews are sugar over feed (get_feeds expands them): feed-family for mixing.
        has_feed_pull = any(
            item.feed is not None or item.youtube is not None or item.hackernews is not None
            for item in self.pull
        )
        has_realestate_pull = any(item.realestate is not None for item in self.pull)
        has_weather_pull = any(item.weather is not None for item in self.pull)
        has_finance_pull = any(item.finance is not None for item in self.pull)
        if not any(item.discord is not None or item.inbox is not None for item in self.push):
            raise ValueError(
                "push must contain a discord or inbox target (file alone is not enough)"
            )
        if has_realestate_pull and (has_research_pull or has_feed_pull):
            raise ValueError("pull cannot mix realestate with feed or research items")
        if has_realestate_pull:
            seen_urls: set[str] = set()
            for item in self.pull:
                if item.realestate is None:
                    continue
                url = item.realestate.url
                if url in seen_urls:
                    raise ValueError(f"pull has duplicate realestate url: {url}")
                seen_urls.add(url)
        if has_research_pull and has_feed_pull:
            raise ValueError("pull cannot mix feed and research items")
        if has_weather_pull and (has_feed_pull or has_research_pull or has_realestate_pull):
            raise ValueError("pull cannot mix weather with other pull types")
        if has_weather_pull and sum(1 for item in self.pull if item.weather is not None) > 1:
            raise ValueError("pull can have at most one weather item")
        if has_finance_pull and (
            has_feed_pull or has_research_pull or has_realestate_pull or has_weather_pull
        ):
            raise ValueError("pull cannot mix finance with other pull types")
        if has_finance_pull and sum(1 for item in self.pull if item.finance is not None) > 1:
            raise ValueError("pull can have at most one finance item")
        release_repos = [item.release.repo for item in self.pull if item.release is not None]
        if release_repos and len(release_repos) != len(self.pull):
            raise ValueError("pull cannot mix release with other pull types")
        if len(set(release_repos)) != len(release_repos):
            raise ValueError("pull has a duplicate release repo")
        if self.releases is not None and not release_repos:
            raise ValueError("releases settings need release pull items")
        return self


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    discord: _GlobalDiscord | None = None
    inbox: _GlobalInbox | None = None
    fred: _GlobalFred | None = None
    feeds: _Feeds | None = None
    llm: _GlobalLLM | None = None
    curate: _GlobalCurate | None = None
    research: _GlobalResearch | None = None
    summarize: _GlobalSummarize | None = None
    ignore: _Ignore | None = None
    skip: _Skip | None = None
    description: _TextTransform | None = None
    title: _TextTransform | None = None
    youtube: _YouTube | None = None
    retention: _Retention | None = None
    tasks: list[_Task]

    @model_validator(mode="after")
    def _check_unique_task_names(self):
        seen: set[str] = set()
        dupes = sorted({t.name for t in self.tasks if t.name in seen or seen.add(t.name)})
        if dupes:
            raise ValueError(f"duplicate task name: {', '.join(dupes)}")
        return self


def _fmt_loc(loc: tuple, tasks: Any = None) -> str:
    """`tasks[3].pull` → `tasks[news].pull`: an index means little once tasks come from several files."""
    parts = []
    for i, p in enumerate(loc):
        if isinstance(p, int) and i == 1 and loc[0] == "tasks" and isinstance(tasks, list):
            task = tasks[p] if p < len(tasks) else None
            name = task.get("name") if isinstance(task, dict) else None
            parts.append(f"[{name}]" if isinstance(name, str) else f"[{p}]")
        else:
            parts.append(f"[{p}]" if isinstance(p, int) else ("." + p if parts else p))
    return "".join(parts)


def validate_config(config: dict) -> list[str]:
    try:
        _Config.model_validate(config)
        return []
    except ValidationError as exc:
        tasks = config.get("tasks") if isinstance(config, dict) else None
        return [
            f"{_fmt_loc(e['loc'], tasks) or 'config'}: {e['msg'].removeprefix('Value error, ')}"
            for e in exc.errors()
        ]
