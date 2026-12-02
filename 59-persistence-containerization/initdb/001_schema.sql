-- 第 59 课初始化脚本：容器第一次创建数据目录时自动执行。
-- 所有语句都应可重复执行，避免迁移脚本重跑时把已有数据结构弄坏。

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    description text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id text PRIMARY KEY,
    owner_id text NOT NULL,
    title text NOT NULL,
    content text NOT NULL,
    -- 本课用 3 维向量便于阅读；真实 RAG 通常使用 1536 或 1024 维。
    embedding vector(3) NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    version integer NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT documents_metadata_object CHECK (jsonb_typeof(metadata) = 'object')
);

-- HNSW 是 pgvector 的近似最近邻索引；cosine 距离适合归一化后的文本向量。
CREATE INDEX IF NOT EXISTS documents_embedding_hnsw
    ON documents USING hnsw (embedding vector_cosine_ops);

CREATE INDEX IF NOT EXISTS documents_owner_idx ON documents (owner_id);

CREATE TABLE IF NOT EXISTS query_audit (
    audit_id bigserial PRIMARY KEY,
    user_id text NOT NULL,
    query_text text NOT NULL,
    matched_doc_ids text[] NOT NULL DEFAULT '{}',
    trace_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 迁移记录使用 ON CONFLICT，重复执行初始化脚本不会制造重复版本。
INSERT INTO schema_migrations (version, description)
VALUES ('001', 'initial documents and query audit schema')
ON CONFLICT (version) DO NOTHING;

-- 一条可重复的种子记录，方便启动后用余弦距离查询验证扩展和索引。
INSERT INTO documents (doc_id, owner_id, title, content, embedding, metadata)
VALUES (
    'doc-hangzhou-001',
    'alice',
    '杭州周末路线',
    '西湖、灵隐寺和河坊街的两日轻松路线。',
    '[0.12,0.34,0.56]'::vector,
    '{"source": "course", "language": "zh"}'::jsonb
)
ON CONFLICT (doc_id) DO NOTHING;
