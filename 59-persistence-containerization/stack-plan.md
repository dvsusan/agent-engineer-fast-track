# DataPilot 依赖栈启动计划

- 生成时间：`2026-12-01T06:49:57+00:00`
- Compose 命令：`docker-compose`
- Docker daemon：`unavailable`

## 启动

```bash
cp .env.example .env
# 打开 .env，把两个 change-me-local-only 改成自己的本地密码
docker-compose up -d
docker-compose ps
```

## 验证 PostgreSQL 与 pgvector

```bash
docker-compose exec postgres psql -U datapilot -d datapilot -c "SELECT extversion FROM pg_extension WHERE extname='vector';"
docker-compose exec postgres psql -U datapilot -d datapilot -c "SELECT doc_id, embedding <=> '[0.12,0.34,0.56]'::vector AS distance FROM documents ORDER BY distance LIMIT 3;"
```

## 验证 Redis 与 AOF

```bash
docker-compose exec redis redis-cli -a "$REDIS_PASSWORD" ping
docker-compose exec redis redis-cli -a "$REDIS_PASSWORD" info persistence | grep aof_enabled
```

## 真实健康检查

```bash
.venv/bin/python stack_doctor.py live --env-file .env
```

## 停止

```bash
docker-compose stop
# 只有确认不需要持久化数据时才执行 down -v；它会删除命名卷。
docker-compose down -v
```

## 静态检查摘要

| 检查 | 结果 |
|---|---|
| `env_required_keys` | 通过 |
| `env_passwords_are_template` | 通过 |
| `env_no_real_secret` | 通过 |
| `compose_services` | 通过 |
| `compose_postgres_image` | 通过 |
| `compose_redis_image` | 通过 |
| `compose_healthchecks` | 通过 |
| `compose_loopback_ports` | 通过 |
| `compose_named_volumes` | 通过 |
| `compose_init_mount` | 通过 |
| `compose_redis_aof` | 通过 |
| `compose_restart_policy` | 通过 |
| `compose_password_interpolation` | 通过 |
| `compose_no_secret_literal` | 通过 |
| `sql_vector_extension` | 通过 |
| `sql_documents_table` | 通过 |
| `sql_vector_column` | 通过 |
| `sql_hnsw_index` | 通过 |
| `sql_audit_table` | 通过 |
| `sql_migration_table` | 通过 |
| `sql_idempotent_seed` | 通过 |
| `sql_no_destructive` | 通过 |
| `compose_config_rendered` | 通过 |
| `all` | 通过 |
