-- Bug Fix 工作流数据库 schema
-- 设计依据：Bug_Fix工作流_V1.1_设计补全.md §3、§4
-- 迁移策略：PRAGMA user_version 递增，store.py 内按版本执行升级脚本

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

-- ---------------------------------------------------------------- 工作流定义

CREATE TABLE IF NOT EXISTS workflow_def (
    id            TEXT    NOT NULL,
    version       INTEGER NOT NULL,
    yaml_sha256   TEXT    NOT NULL,
    yaml_text     TEXT    NOT NULL,
    loaded_at     TEXT    NOT NULL,
    PRIMARY KEY (id, version)
);

-- ---------------------------------------------------------------- 运行实例

CREATE TABLE IF NOT EXISTS workflow_run (
    id              TEXT    PRIMARY KEY,
    def_id          TEXT    NOT NULL,
    def_version     INTEGER NOT NULL,
    status          TEXT    NOT NULL,
    -- 规范化后的 Bug 输入（JSON）
    bug_input_json  TEXT    NOT NULL DEFAULT '{}',
    -- 工作流上下文：节点输出快照（JSON）
    context_json    TEXT    NOT NULL DEFAULT '{}',
    -- 循环状态：{"analysis_repro": {"round": 2, "consecutive_stalls": 0}}
    loop_state_json TEXT    NOT NULL DEFAULT '{}',
    -- 当前执行到的节点 key（可为 NULL）
    current_node    TEXT,
    created_at      TEXT    NOT NULL,
    started_at      TEXT,
    ended_at        TEXT,
    error_json      TEXT,
    -- 终止原因，如 "cancelled by user"
    finish_reason   TEXT
);

CREATE INDEX IF NOT EXISTS idx_run_status  ON workflow_run(status);
CREATE INDEX IF NOT EXISTS idx_run_created ON workflow_run(created_at);

-- ---------------------------------------------------------------- 节点执行

CREATE TABLE IF NOT EXISTS node_run (
    id                TEXT    PRIMARY KEY,
    run_id            TEXT    NOT NULL REFERENCES workflow_run(id) ON DELETE CASCADE,
    node_key          TEXT    NOT NULL,
    -- 循环轮次（分析↔复现循环）
    iteration         INTEGER NOT NULL DEFAULT 0,
    -- 重试次数
    attempt           INTEGER NOT NULL DEFAULT 0,
    status            TEXT    NOT NULL,
    input_json        TEXT,
    output_json       TEXT,
    error_json        TEXT,
    started_at        TEXT,
    ended_at          TEXT,
    -- Agent 节点租约
    lease_owner       TEXT,
    lease_expires_at  TEXT,
    -- 提交凭据，防止迟到提交
    claim_token       TEXT,
    -- Agent 连续租约过期次数
    lease_expiries    INTEGER NOT NULL DEFAULT 0,
    duration_ms       INTEGER,
    -- background 节点的外部任务句柄（日志/退出码/pid 路径），跨进程续跑用
    external_json     TEXT,
    UNIQUE(run_id, node_key, iteration, attempt)
);

CREATE INDEX IF NOT EXISTS idx_node_run_run    ON node_run(run_id);
CREATE INDEX IF NOT EXISTS idx_node_run_status ON node_run(status);
CREATE INDEX IF NOT EXISTS idx_node_run_lease  ON node_run(status, lease_expires_at);

-- ---------------------------------------------------------------- 事件日志

CREATE TABLE IF NOT EXISTS run_event (
    run_id    TEXT    NOT NULL REFERENCES workflow_run(id) ON DELETE CASCADE,
    seq       INTEGER NOT NULL,
    ts        TEXT    NOT NULL,
    type      TEXT    NOT NULL,
    node_key  TEXT,
    iteration INTEGER,
    payload   TEXT    NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_event_run ON run_event(run_id, seq);

-- ---------------------------------------------------------------- 产物

CREATE TABLE IF NOT EXISTS artifact (
    id          TEXT    PRIMARY KEY,
    run_id      TEXT    NOT NULL REFERENCES workflow_run(id) ON DELETE CASCADE,
    node_run_id TEXT,
    name        TEXT    NOT NULL,
    rel_path    TEXT    NOT NULL,
    sha256      TEXT    NOT NULL,
    bytes       INTEGER NOT NULL,
    mime        TEXT,
    created_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_artifact_run  ON artifact(run_id);
CREATE INDEX IF NOT EXISTS idx_artifact_node ON artifact(node_run_id);

-- ---------------------------------------------------------------- 设备锁

CREATE TABLE IF NOT EXISTS device_lock (
    device_id    TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    node_run_id  TEXT,
    acquired_at  TEXT NOT NULL,
    expires_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lock_expires ON device_lock(expires_at);

-- ---------------------------------------------------------------- 推进租约
--
-- 单实例部署是设计前提（§1.3），但现实里同一个库会被两个进程打开：
-- MCP server（DSH 拉起）与 Web 控制台（ensure_web_console 拉起）指向同一个
-- ``bugfix.db``。前者在建运行/提交 agent 结果时同步推进，后者有 5 秒心跳也会
-- 推进同一个 run —— 于是同一个节点被两个进程各跑一遍。
--
-- 实测证据：两个 Runtime 指向同一个库、同一个 run，能力被**执行了两次**，
-- ``node_run`` 里留下 att0 与 att1 两条记录。对 ``build`` 来说是编两遍包，
-- 对 ``deploy`` 来说是刷两次机。
--
-- 这张表把「谁在推这个 run」变成库里的可见状态，语义与 device_lock 一致：
-- 有过期时间、所有者可续租、崩溃后到期自然放行。

CREATE TABLE IF NOT EXISTS run_lock (
    run_id      TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_run_lock_expires ON run_lock(expires_at);

-- ---------------------------------------------------------------- 人工介入

CREATE TABLE IF NOT EXISTS human_action (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL REFERENCES workflow_run(id) ON DELETE CASCADE,
    node_run_id TEXT,
    action      TEXT NOT NULL,
    reason      TEXT,
    payload     TEXT,
    actor       TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_human_run ON human_action(run_id);
