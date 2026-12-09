document.addEventListener('DOMContentLoaded', function () {
    const migrationsTable = document.getElementById('migrationsTable');
    const migrationForm = document.getElementById('migrationForm');
    const migSourceServer = document.getElementById('mig_source_server');
    const migSourceDb = document.getElementById('mig_source_db');
    const migDestServer = document.getElementById('mig_dest_server');
    const migSourceVersionInput = document.getElementById('mig_source_version');
    const migDestVersionInput = document.getElementById('mig_dest_version');

    window.renderMigrationsTable = function () {
        const table = document.getElementById('migrationsTable');
        if (!table) return;
        const tbody = table.querySelector('tbody');
        if (!tbody) return;

        const standardMigrations = (window.migrationsData || []).filter(m => m.backup_share_path !== 'data_migration');
        tbody.innerHTML = '';

        const ths = table.querySelectorAll('thead th');
        ths.forEach((th, idx) => {
            if (window.isColVisible ? window.isColVisible('migrationsTable', idx) : true) th.classList.remove('col-hidden');
            else th.classList.add('col-hidden');
        });

        if (standardMigrations.length === 0) {
            tbody.innerHTML = `<tr><td colspan="9" class="text-center py-4 text-slate-500">Nenhuma tarefa recente.</td></tr>`;
            return;
        }

        standardMigrations.forEach(mig => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';

            let statusBadge = mig.status === 'Success' ? `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-900/50 text-cyan-400 border border-emerald-700/50">Success</span>` : (mig.status === 'Failed' ? `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50">Failed</span>` : `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">${mig.status}</span>`);
            let progress = mig.percentage || 0;
            let progressBar = `<div class="w-full bg-slate-800/60 rounded-full h-2.5 border border-slate-600/50"><div class="bg-blue-600 h-2.5 rounded-full transition-all duration-500" style="width: ${progress}%"></div></div><span class="text-xs text-slate-400 mt-1 block">${progress}%</span>`;
            const logLink = `<div class="flex items-center gap-2">
                <a href="/migration_details/${mig.id}" class="text-blue-400 hover:text-blue-300 hover:underline">Ver Detalhes</a>
                <a href="/download_migration_log/${mig.id}" title="Baixar Arquivo de Log" class="text-slate-400 hover:text-purple-400 transition-colors">
                    <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4"></path></svg>
                </a>
            </div>`;

            let actionButtons = '';
            if (['Running', 'Pending', 'Backing up', 'Restoring'].includes(mig.status)) {
                actionButtons += `<button data-migration-id="${mig.id}" class="ml-2 text-red-400 hover:underline cancel-migration-btn">Cancelar</button>`;
            } else if (mig.status === 'Failed') {
                actionButtons += `<button data-migration-id="${mig.id}" class="ml-2 text-xs text-emerald-400 hover:underline mark-success-migration-btn" title="Alterar status para Sucesso">Marcar Sucesso</button>`;
                actionButtons += `<button data-task-type="migration" data-task-id="${mig.id}" class="ml-2 text-xs text-cyan-400 hover:underline analyze-ai-btn">Analisar</button>`;
                actionButtons += `<button data-migration-id="${mig.id}" class="ml-2 text-xs text-blue-400 hover:underline retry-migration-btn">Retentar</button>`;
            } else if (mig.status === 'Success') {
                actionButtons += `<button data-task-type="migration" data-task-id="${mig.id}" class="ml-2 text-xs text-cyan-400 hover:underline analyze-ai-btn">Analisar</button>`;
            }

            const colVis = idx => (window.isColVisible ? window.isColVisible('migrationsTable', idx) : true);

            const srcHost = mig.source_server_host || (window.serversData && window.serversData[mig.source_server_id] ? window.serversData[mig.source_server_id].host : '');
            const dstHost = mig.destination_server_host || (window.serversData && window.serversData[mig.destination_server_id] ? window.serversData[mig.destination_server_id].host : '');

            const srvDisplay = `
                <div class="flex flex-col gap-1 max-w-[200px]" title="Origem: ${mig.source_server_name}${srcHost ? ' (' + srcHost + ')' : ''} → Destino: ${mig.destination_server_name}${dstHost ? ' (' + dstHost + ')' : ''}">
                    <div class="flex items-center gap-1.5 text-xs truncate">
                        <span class="text-[9px] font-semibold text-emerald-400 bg-emerald-950/80 px-1 py-0.5 rounded border border-emerald-700/50 uppercase flex-shrink-0">Origem</span>
                        <span class="font-medium text-slate-200 truncate">${mig.source_server_name}</span>
                        ${srcHost ? `<span class="text-[11px] text-slate-400 font-mono truncate">(${srcHost})</span>` : ''}
                    </div>
                    <div class="flex items-center gap-1.5 text-xs truncate">
                        <span class="text-[9px] font-semibold text-blue-400 bg-blue-950/80 px-1 py-0.5 rounded border border-blue-700/50 uppercase flex-shrink-0">Destino</span>
                        <span class="font-medium text-slate-200 truncate">${mig.destination_server_name}</span>
                        ${dstHost ? `<span class="text-[11px] text-slate-400 font-mono truncate">(${dstHost})</span>` : ''}
                    </div>
                </div>
            `;

            row.innerHTML = `
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${colVis(0) ? '' : 'col-hidden'}">${mig.created_at}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${colVis(1) ? '' : 'col-hidden'}">${statusBadge}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${colVis(2) ? '' : 'col-hidden'}">${srvDisplay}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${colVis(3) ? '' : 'col-hidden'}" title="${mig.source_database_name}"><div class="truncate max-w-[130px] font-mono text-xs">${mig.source_database_name}</div></td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${colVis(4) ? '' : 'col-hidden'}" title="${mig.new_db_name}"><div class="truncate max-w-[130px] font-mono text-xs">${mig.new_db_name}</div></td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${colVis(5) ? '' : 'col-hidden'}">${mig.duration || '...'}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm min-w-[140px] ${colVis(6) ? '' : 'col-hidden'}">${progressBar}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${colVis(7) ? '' : 'col-hidden'}">${logLink}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${colVis(8) ? '' : 'col-hidden'}">${actionButtons}</td>
            `;
            tbody.appendChild(row);
        });
    };

    window.toggleCloneColumnMenu = function(e) {
        if (e) e.stopPropagation();
        const menu = document.getElementById('cloneColumnToggleMenu');
        if (menu) menu.classList.toggle('hidden');
    };

    document.addEventListener('click', (e) => {
        const menu = document.getElementById('cloneColumnToggleMenu');
        const btn = document.getElementById('cloneColumnToggleBtn');
        if (menu && !menu.classList.contains('hidden')) {
            if (!menu.contains(e.target) && e.target !== btn && (!btn || !btn.contains(e.target))) {
                menu.classList.add('hidden');
            }
        }
    });

    const cloneColCheckboxes = document.querySelectorAll('.clone-col-checkbox');

    function applyCloneColumnVisibility() {
        const checkboxes = document.querySelectorAll('.clone-col-checkbox');
        checkboxes.forEach(cb => {
            const colIdx = cb.getAttribute('data-col');
            const isVisible = cb.checked;
            document.querySelectorAll(`.clone-col-${colIdx}`).forEach(el => {
                if (isVisible) {
                    el.classList.remove('hidden');
                } else {
                    el.classList.add('hidden');
                }
            });
        });
    }

    function loadCloneColumnPreferences() {
        try {
            const saved = localStorage.getItem('clone_col_visibility');
            if (saved) {
                const prefs = JSON.parse(saved);
                document.querySelectorAll('.clone-col-checkbox').forEach(cb => {
                    const colIdx = cb.getAttribute('data-col');
                    if (prefs[colIdx] !== undefined) {
                        cb.checked = prefs[colIdx];
                    }
                });
            }
        } catch(e) {}
    }

    function saveCloneColumnPreferences() {
        const prefs = {};
        document.querySelectorAll('.clone-col-checkbox').forEach(cb => {
            prefs[cb.getAttribute('data-col')] = cb.checked;
        });
        localStorage.setItem('clone_col_visibility', JSON.stringify(prefs));
    }

    document.querySelectorAll('.clone-col-checkbox').forEach(cb => {
        cb.addEventListener('change', () => {
            applyCloneColumnVisibility();
            saveCloneColumnPreferences();
        });
    });

    loadCloneColumnPreferences();

    if (migSourceServer && migSourceDb) {
        migSourceServer.addEventListener('change', async () => {
            const serverId = migSourceServer.value;
            console.log("Servidor Origem selecionado para Move DB:", serverId);
            migSourceVersionInput.value = (window.serversData && window.serversData[serverId]) ? (window.serversData[serverId].version || '') : '';

            migSourceDb.innerHTML = '<option class="text-slate-400" value="" disabled selected>Carregando...</option>';
            migSourceDb.disabled = true;

            if (!serverId) {
                migSourceDb.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione um servidor primeiro</option>';
                return;
            }

            try {
                const response = await fetch(`/api/databases/${serverId}`);
                const dbs = await response.json();
                if (dbs.error) throw new Error(dbs.error);

                migSourceDb.innerHTML = '<option value="" disabled selected>Selecione a base de dados</option>';
                dbs.forEach(db => migSourceDb.add(new Option(db, db)));
                migSourceDb.disabled = false;
                console.log("Bancos de dados carregados com sucesso.");
            } catch (error) {
                console.error("Erro ao carregar bancos de dados:", error);
                migSourceDb.innerHTML = '<option class="text-red-400" value="" disabled selected>Erro ao carregar</option>';
            }
        });
    }

    if (migDestServer) {
        migDestServer.addEventListener('change', () => {
            const serverId = migDestServer.value;
            migDestVersionInput.value = (window.serversData && window.serversData[serverId]) ? (window.serversData[serverId].version || '') : '';
            if (window.updateMaskingAvailability) window.updateMaskingAvailability('mig_dest_server', 'mig_masking_enabled');
        });
    }

    // Lógica para carregar schemas
    const migSchemasOnly = document.getElementById('mig_schemas_only');
    const migSchemasContainer = document.getElementById('mig_schemas_container');
    const migSchemasSelect = document.getElementById('mig_schemas_select');
    const migSchemasInput = document.getElementById('mig_schemas_input');

    async function loadSchemas() {
        if (!migSchemasSelect) return;
        const serverId = migSourceServer.value;
        const dbName = migSourceDb.value;

        if (!serverId || !dbName) {
            migSchemasSelect.innerHTML = '<option disabled>Selecione origem e banco primeiro</option>';
            migSchemasInput.value = '';
            return;
        }

        migSchemasSelect.innerHTML = '<option disabled selected>Carregando schemas...</option>';
        try {
            const response = await fetch(`/api/schemas/${serverId}/${dbName}`);
            const schemas = await response.json();
            if (schemas.error) throw new Error(schemas.error);

            migSchemasSelect.innerHTML = '';
            schemas.forEach(schema => {
                const opt = document.createElement('option');
                opt.value = schema;
                opt.textContent = schema;
                migSchemasSelect.appendChild(opt);
            });
            updateSchemasInput();
        } catch (error) {
            console.error("Erro ao carregar schemas:", error);
            migSchemasSelect.innerHTML = '<option class="text-red-400" disabled>Erro ao carregar schemas</option>';
            migSchemasInput.value = '';
        }
    }

    function updateSchemasInput() {
        if (!migSchemasSelect || !migSchemasInput) return;
        const selected = Array.from(migSchemasSelect.selectedOptions).map(opt => opt.value);
        migSchemasInput.value = selected.join(',');
    }

    if (migSchemasOnly) {
        migSchemasOnly.addEventListener('change', () => {
            if (migSchemasOnly.checked) {
                migSchemasContainer.classList.remove('hidden');
                loadSchemas();
            } else {
                migSchemasContainer.classList.add('hidden');
                migSchemasInput.value = '';
            }
        });
    }

    if (migSourceDb) {
        migSourceDb.addEventListener('change', () => {
            if (migSchemasOnly && migSchemasOnly.checked) {
                loadSchemas();
            }
        });
    }

    if (migSchemasSelect) {
        migSchemasSelect.addEventListener('change', updateSchemasInput);
    }

    if (migrationForm) {
        migrationForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            const startMigrationBtn = document.getElementById('startMigrationBtn');
            startMigrationBtn.disabled = true;
            startMigrationBtn.textContent = 'Iniciando...';
            try {
                const response = await fetch('/clone_db/start_migration', { method: 'POST', body: new FormData(migrationForm) });
                const result = await response.json();
                if (!response.ok) throw new Error(result.message || 'Erro no servidor.');
                if (window.showToast) window.showToast(result.message, 'success');
                const newMigrationEntry = { ...result.migration_details, status: 'Pending' };
                window.migrationsData = window.migrationsData || [];
                window.migrationsData.unshift(newMigrationEntry);
                window.renderMigrationsTable();
                migrationForm.reset();
                if (migSchemasContainer) migSchemasContainer.classList.add('hidden');
                if (migSourceDb) { migSourceDb.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione um servidor</option>'; migSourceDb.disabled = true; }
                if (window.monitorBackupProgress) window.monitorBackupProgress(result.migration_details.task_id);
            } catch (error) { if (window.showToast) window.showToast(`Erro ao iniciar: ${error.message}`, 'error');
            } finally { startMigrationBtn.disabled = false; startMigrationBtn.textContent = 'Executar Move DB'; }
        });
    }

    if (migrationsTable) {
        migrationsTable.addEventListener('click', async function (e) {
            const target = e.target;
            if (target.classList.contains('cancel-migration-btn')) {
                e.preventDefault();
                if (confirm('Tem certeza que deseja cancelar esta migração?')) {
                    try {
                        const response = await fetch(`/clone_db/cancel_migration_execution/${target.dataset.migrationId}`, { method: 'POST' });
                        const result = await response.json();
                        if (!response.ok) throw new Error(result.message);
                        if (window.showToast) window.showToast(result.message, 'success');
                    } catch (error) { if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error'); }
                }
            } else if (target.classList.contains('mark-success-migration-btn')) {
                e.preventDefault();
                const migrationId = target.dataset.migrationId;
                if (!confirm('Deseja alterar o status desta migração para Success?')) return;
                try {
                    const response = await fetch(`/api/migration/${encodeURIComponent(migrationId)}/change_status`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ status: 'Success' })
                    });
                    const result = await response.json();
                    if (result.status === 'success') {
                        if (typeof window.showToast === 'function') window.showToast(result.message, 'success');
                        if (typeof window.loadMigrationsLazy === 'function') window.loadMigrationsLazy(1, false);
                    } else {
                        if (typeof window.showToast === 'function') window.showToast(result.message, 'error');
                    }
                } catch (err) {
                    if (typeof window.showToast === 'function') window.showToast(`Erro: ${err.message}`, 'error');
                }
            } else if (target.classList.contains('retry-migration-btn')) {
                e.preventDefault();
                try {
                    const response = await fetch(`/clone_db/retry_migration/${target.dataset.migrationId}`, { method: 'POST' });
                    const result = await response.json();
                    if (!response.ok) throw new Error(result.message);
                    if (window.showToast) window.showToast(result.message, 'success');
                    window.migrationsData.unshift({ ...result.migration_details, status: 'Pending' });
                    window.renderMigrationsTable();
                    if (window.monitorBackupProgress) window.monitorBackupProgress(result.migration_details.task_id);
                } catch (error) { if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error'); }
            }
        });
    }

    window.loadMigrationsLazy = async function(page = 1, append = false) {
        try {
            const response = await fetch(`/api/data/migrations?page=${page}&per_page=50`);
            const data = await response.json();
            if (!append) window.migrationsData = data.migrations;
            else window.migrationsData = window.migrationsData.concat(data.migrations);
            
            if(window.renderMigrationsTable) window.renderMigrationsTable();
            if(window.renderDataMigrationsTable) window.renderDataMigrationsTable();
        } catch (error) { console.error("Erro ao carregar lazy migrations:", error); }
    };

    const cloneTabBtn = document.getElementById('nav-cloneDb');
    if (cloneTabBtn) {
        cloneTabBtn.addEventListener('click', () => {
            window.loadMigrationsLazy(1, false);
        });
    }
    
    // Auto-render cache at boot
    if (window.migrationsData && window.migrationsData.length > 0) {
        window.renderMigrationsTable();
    }

    // Auto-load if active on page refresh
    setTimeout(() => {
        const cloneContent = document.getElementById('cloneDbTab');
        if (cloneContent && !cloneContent.classList.contains('hidden')) {
            window.loadMigrationsLazy(1, false);
        }
    }, 350);
});