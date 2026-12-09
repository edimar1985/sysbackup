# SysBkpManager - Diretrizes Arquiteturais e Regras Inegociáveis para Agentes de IA

> **AVISO A TODAS AS IAs (Antigravity, Claude, Cursor, Copilot, ChatGPT, etc.):**  
> Este documento define contratos de engenharia, invariantes de negócio e lições aprendidas com bugs críticos já enfrentados e resolvidos em produção.  
> **NÃO remova, simplifique, enfraqueça ou altere as regras e lógicas de resiliência aqui descritas.** Antes de propor qualquer alteração, leia e obedeça integralmente a este documento.

---

## 1. Princípio Fundamental de Chesterton's Fence (Não remova o que você não entende)
- Cada `try/except`, timeout estendido, thread secundária de stderr, verificação de integridade e filtro estrito existente no código foi colocado lá após incidentes reais em produção.
- **NUNCA relaxe consultas no banco de dados** (ex: não troque `Backup.mode == 'physical'` por `Backup.mode.in_(['logical', 'physical'])` ou `Backup.backup_type == 'full'` para "tentar fazer funcionar").
- Se uma consulta falhar em encontrar um item, investigue a causa raiz nos metadados ou no disco, **NUNCA crie fallbacks silenciosos que assumam dados incompletos**.

---

## 2. Invariantes Sagradas de Backup e Restore no PostgreSQL

### A. Backups Físicos de Cluster (`pg_basebackup`)
1. **Nomenclatura Obrigatória**:
   - Todo backup físico de cluster do PostgreSQL é nomeado com **`FULL_CLUSTER`** no arquivo:  
     `{server_name}_FULL_CLUSTER_{YYYYMMDD-HHMMSS}.zip`.
2. **Conteúdo Interno**:
   - Contém internamente o arquivo **`base.tar`** (ou `base.tar.zst`), tabelas/tablespaces (`pg_tblspc/*.tar.zst`) e opcionalmente `pg_wal.tar` e `backup_manifest`.
3. **Cadeia Física (`get_physical_backup_chain`)**:
   - **REGRA DE OURO**: Uma cadeia de restore físico OBRIGATORIAMENTE só pode conter arquivos com `FULL_CLUSTER` no nome.
   - **PROIBIDO**: Jamais inclua dumps lógicos (como `*_postgres_*.zip` ou dumps `*_ALL_*.zip` de rotina de 10 min) numa cadeia de restore físico.
   - **PROIBIDO**: Jamais use `database_name.in_(['postgres', 'ALL'])` para inferir que um backup é físico. Dumps do banco de manutenção `postgres` são lógicos (`pg_dump` com `toc.dat`), não possuem `base.tar` e quebram o restore imediatamente.

### B. Fusão com `pg_combinebackup` (PostgreSQL 17 e 18)
1. **O Primeiro Item DEVE ser o FULL Base**:
   - O `pg_combinebackup` exige categoricamente que o primeiro argumento (`combine_input_0`) seja o backup **FULL base** do cluster (`backup_type == 'full'`).
   - Se o primeiro argumento for outro diferencial intermediário, o PostgreSQL aborta com:  
     `pg_combinebackup: error: backup at "..." is an incremental backup, but the first backup should be a full backup`.
2. **Regra de Backups Diferenciais (`diff`)**:
   - No PostgreSQL 17/18, um backup diferencial (`pg_basebackup --incremental=<manifest_do_full>`) contém todas as alterações acumuladas desde o último FULL.
   - A cadeia de um `diff` contém exatamente **2 itens**:  
     `[FULL_BASE, TARGET_DIFF]`.
   - **NÃO inclua** diferenciais intermediários de dias anteriores na cadeia de um `diff`.
3. **Proibição Absoluta de Restores Incrementais Órfãos**:
   - Um arquivo de backup `diff` ou `incr` (ex: 26 GB) **NÃO É UM DATA DIRECTORY COMPLETO**. Ele contém apenas blocos alterados.
   - Se o FULL base não for localizado, a rotina **DEVE LANÇAR EXCEÇÃO IMEDIATAMENTE** e abortar.
   - **JAMAIS** restaure um `diff`/`incr` diretamente como base independente. Se você enviar apenas o incremental para o servidor remoto, o PostgreSQL 18 rejeita o boot em loop infinito com:  
     `FATAL: this is an incremental backup, not a data directory | HINT: Use pg_combinebackup`.
4. **Detecção do FULL Verdadeiro (`_is_zip_full_backup`)**:
   - Para identificar se um ZIP físico é um FULL ou outro diferencial:
     - No banco: `backup_type == 'full'`.
     - No ZIP: inspecione `backup_label` (se contiver `INCREMENTAL FROM LSN`, NÃO é full) e `backup_manifest` (se contiver `"incremental": true`, NÃO é full).

---

## 3. Performance de Rede e Volumes em Produção
1. **Redes Corporativas de Alta Performance (10 Gbps)**:
   - Os servidores possuem links de 10 Gbps ou superiores.
   - A transferência de clusters de grande porte (> 1 TB) deve usar **OpenSSH nativo** (`sshpass` + SSH) com aceleração de hardware **AES-NI** e streams via pipes compactados (`tar` / `zstd`).
   - **NUNCA** use Paramiko puro (Python puro no espaço do usuário) para transmitir centenas de gigabytes ou terabytes; isso causa estrangulamento de CPU e estouro de timeout.
2. **Dreno de Pipes e Threads Secundárias**:
   - Todo comando remoto que gere saída em stdout/stderr via pipes deve ter stderr drenado por Threads secundárias dedicadas ou arquivos temporários. Se o pipe de stderr encher enquanto o stdin estiver escrevendo, ocorre deadlock silencioso de janela SSH.
3. **Cache Local do FULL Físico Extraído**:
   - Descompactar um FULL físico de ~2 TB leva ~2h30.
   - O worker mantém cache em `/app/backups/migration_temp/physical_cache/full_<id>`. Próximos restores de DIFFs da mesma semana devem reaproveitar esse cache em hard-link, poupando 2h30 por execução.
4. **Timeouts do Celery**:
   - Restores físicos de grandes clusters têm `soft_time_limit=144000` (40 horas) e `time_limit=147600` (41 horas) no `@shared_task` em `app/tasks/restore.py`. NUNCA reduza esses timeouts para valores baixos.

---

## 4. Ambiente Docker e Arquitetura de Execução
1. **Separação de Contêineres**:
   - O SysBkpManager roda múltiplos contêineres: `web` (Gunicorn/Flask) e `celery_worker`.
   - As tarefas assíncronas de backup e restore executam **exclusivamente no `celery_worker`**.
2. **Deploy de Alterações de Código**:
   - O código em produção é copiado no Dockerfile via `COPY . .`.
   - Se você editar arquivos como `app/tasks/restore.py`:
     - O contêiner do Celery Worker **deve receber o arquivo atualizado** (`docker cp app/tasks/restore.py <celery_container>:/app/app/tasks/restore.py` ou `docker compose build celery_worker && docker compose up -d`).
     - Apenas reiniciar (`docker restart`) sem atualizar os arquivos dentro do contêiner continuará rodando a versão antiga da imagem Docker.

---

## 5. Histórico de Regressões e Erros Conhecidos (Post-Mortem)

| ID do Caso | Sintoma / Erro | Causa Raiz | Solução Obrigatória |
| :--- | :--- | :--- | :--- |
| **P-01** | `empty file` / `Directory not empty` ao descompactar `.zst` | Stream de tar/zstd consumido duas vezes ou processo `tar` órfão segurando descritores. | Consumo único do stream, eliminação de processos órfãos e dreno de stderr em arquivo temporário. |
| **P-02** | `SoftTimeLimitExceeded` após 23h de restore | Transferência lenta via Paramiko (Python puro) em cluster de 2 TB e timeout de 24h. | OpenSSH nativo (`sshpass` + SSH), AES-NI, stream 10 Gbps e timeout de 40h no Celery. |
| **P-03** | `base.tar não encontrado dentro do ZIP ..._postgres_...` | Query incluiu dump lógico do banco de manutenção `postgres` como pai físico do cluster. | Exigir `FULL_CLUSTER` estrito no nome do arquivo e descartar sumariamente dumps lógicos como `_postgres_` e `_ALL_`. |
| **P-04** | `FATAL: this is an incremental backup, not a data directory` em loop de 1h+ | Fallback permitiu restaurar um backup diferencial de 26 GB isolado sem o FULL base. | Proibição absoluta de restores órfãos. Se o FULL não for localizado, lançar exceção imediatamente. |
| **P-05** | `pg_combinebackup: the first backup should be a full backup` | Varredura de disco pegou o diferencial do dia anterior (10/10) em vez do FULL base (06/10). | Função `_is_zip_full_backup` que valida metadados do ZIP e garante que o item 0 seja o FULL verdadeiro. |
| **P-06** | `FATAL: recovery ended before configured recovery target was reached` em loop | `target_time` além do último WAL gravado no archive e auto-restart do systemd mascarando `is-failed`. | Auto-recuperação acionada diretamente ao detectar o erro no stream de log do Postgres; remoção de `recovery_target_time` do `postgresql.auto.conf` e promoção no ponto máximo consistente. |
| **P-07** | Falso "Success" (100%) após timeout no recovery | `restore.py` esgotava `max_retries` e continuava a execução sem lançar exceção. | Se `not recovery_finished`, OBRIGATORIAMENTE lançar `raise Exception(...)` marcando a tarefa como `Failed`. |

---

## 6. Padronização Obrigatória de Fuso Horário (Timezone Brasília)
1. **Fuso Global**: Todo o sistema opera nativamente no fuso horário **`America/Sao_Paulo` (Horário de Brasília, UTC-3)**.
2. **Dependência `tzdata` no Dockerfile**: A imagem `python:3.11-slim-bookworm` DEVE conter o pacote `tzdata` instalado via apt-get e `/etc/localtime` linkado para `/usr/share/zoneinfo/America/Sao_Paulo`.
3. **Coerência de Metadados e Arquivos**: O nome do arquivo no disco (`time.strftime`), as queries de busca de WAL e a exibição em logs devem converter explicitamente para `America/Sao_Paulo` (`get_local_datetime`), evitando misturar fusos UTC e local com lacunas de 3 horas.

---

## 7. Procedimento Obrigatório Antes de Concluir Tarefas
Toda alteração nos arquivos de tasks (`restore.py`, `backup.py`, etc.) deve:
1. Passar na validação de compilação Python: `python -m py_compile app/tasks/restore.py`.
2. Executar e passar na suíte de testes de regressão: `python -m unittest tests/test_restore_regression.py`.
3. Preservar todos os comentários e docstrings existentes.
