function escapeHtml(unsafe) {
    return (unsafe || "").toString()
         .replace(/&/g, "&amp;")
         .replace(/</g, "&lt;")
         .replace(/>/g, "&gt;")
         .replace(/"/g, "&quot;")
         .replace(/'/g, "&#039;");
}

document.addEventListener('DOMContentLoaded', function () {
    const dataMigrationsTableBody = document.getElementById('dataMigrationsTableBody');
    const dataMigrationForm = document.getElementById('dataMigrationForm');
    const dmSourceServer = document.getElementById('dm_source_server');
    const dmSourceDb = document.getElementById('dm_source_db');
    const dmSourceSchema = document.getElementById('dm_source_schema');
    const dmTablesList = document.getElementById('dm_tables_list');
    const dmDestServer = document.getElementById('dm_dest_server');
    const dmAnalyzeBtn = document.getElementById('dm_analyze_btn');
    const dmValidateBtn = document.getElementById('dm_validate_btn');
    let currentMigrationSchema = [];

    window.renderDataMigrationsTable = function () {
        if (!dataMigrationsTableBody) return;
        dataMigrationsTableBody.innerHTML = '';
        const dataMigrations = (window.migrationsData || []).filter(m => m.backup_share_path === 'data_migration');

        if (dataMigrations.length === 0) {
            dataMigrationsTableBody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-slate-500">Nenhuma tarefa recente.</td></tr>`;
            applyColumnVisibility();
            return;
        }
        dataMigrations.forEach(mig => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';

            let statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">${mig.status}</span>`;
            if (mig.status === 'Success') statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-900/50 text-cyan-400 border border-emerald-700/50">Success</span>`;
            else if (mig.status === 'Failed') statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50">Failed</span>`;

            let progress = mig.percentage || 0;
            let progressBar = `<div class="w-full bg-slate-800/60 rounded-full h-2.5 dark:bg-slate-800/80 border border-slate-600/50"><div class="bg-blue-600 h-2.5 rounded-full transition-all duration-500" style="width: ${progress}%"></div></div><span class="text-xs text-slate-400 mt-1 block">${progress}%</span>`;

            row.innerHTML = `
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 dm-col-0">${escapeHtml(mig.created_at)}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm dm-col-1">${statusBadge}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 dm-col-2"><div class="flex flex-col"><span class="text-xs text-slate-400">De: ${escapeHtml(mig.source_database_name)}</span><span class="text-xs text-cyan-400">Para: ${escapeHtml(mig.new_db_name)}</span></div></td>
            <td class="px-6 py-4 whitespace-nowrap text-sm min-w-[140px] dm-col-3">${progressBar}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm dm-col-4">
                ${mig.log_file ? `<a href="/migration_details/${mig.id}" class="text-blue-400 hover:text-blue-300 hover:underline">Ver Detalhes</a> | <a href="/download_migration_log/${mig.id}" class="text-purple-400 hover:text-purple-300 hover:underline">Baixar</a>` : (mig.error_details ? `<span class="text-red-400 font-mono text-xs break-all" title="${escapeHtml(mig.error_details)}">${escapeHtml(mig.error_details.substring(0, 50))}...</span>` : '<span class="text-gray-600">-</span>')}
            </td>`;
            dataMigrationsTableBody.appendChild(row);
        });
        applyColumnVisibility();
    };

    window.toggleDmColumnMenu = function(e) {
        if (e) e.stopPropagation();
        const menu = document.getElementById('dmColumnToggleMenu');
        if (menu) menu.classList.toggle('hidden');
    };

    document.addEventListener('click', (e) => {
        const menu = document.getElementById('dmColumnToggleMenu');
        const btn = document.getElementById('dmColumnToggleBtn');
        if (menu && !menu.classList.contains('hidden')) {
            if (!menu.contains(e.target) && e.target !== btn && (!btn || !btn.contains(e.target))) {
                menu.classList.add('hidden');
            }
        }
    });

    function applyColumnVisibility() {
        const checkboxes = document.querySelectorAll('.dm-col-checkbox');
        checkboxes.forEach(cb => {
            const colIdx = cb.getAttribute('data-col');
            const isVisible = cb.checked;
            document.querySelectorAll(`.dm-col-${colIdx}`).forEach(el => {
                if (isVisible) {
                    el.classList.remove('hidden');
                } else {
                    el.classList.add('hidden');
                }
            });
        });
    }

    function loadColumnPreferences() {
        try {
            const saved = localStorage.getItem('dm_col_visibility');
            if (saved) {
                const prefs = JSON.parse(saved);
                document.querySelectorAll('.dm-col-checkbox').forEach(cb => {
                    const colIdx = cb.getAttribute('data-col');
                    if (prefs[colIdx] !== undefined) {
                        cb.checked = prefs[colIdx];
                    }
                });
            }
        } catch(e) {}
    }

    function saveColumnPreferences() {
        const prefs = {};
        document.querySelectorAll('.dm-col-checkbox').forEach(cb => {
            prefs[cb.getAttribute('data-col')] = cb.checked;
        });
        localStorage.setItem('dm_col_visibility', JSON.stringify(prefs));
    }

    document.querySelectorAll('.dm-col-checkbox').forEach(cb => {
        cb.addEventListener('change', () => {
            applyColumnVisibility();
            saveColumnPreferences();
        });
    });

    loadColumnPreferences();

    function updateConnectionPanel(prefix, selectElement) {
        const option = selectElement.options[selectElement.selectedIndex];
        if (!option || option.disabled) return;
        const indicator = document.getElementById(`${prefix}_status_indicator`);
        const statusText = document.getElementById(`${prefix}_status_text`);
        if (indicator && statusText) {
            indicator.className = "w-2 h-2 rounded-full bg-yellow-500 animate-pulse";
            statusText.textContent = "VERIFICANDO...";
            statusText.className = "text-[10px] font-medium text-yellow-500 uppercase tracking-wider";
        }
    }

    async function loadTablesForSchema(serverId, dbName, schemaName) {
        if (!dmTablesList) return;
        if (!serverId || !dbName) {
            dmTablesList.innerHTML = '<p class="text-slate-500 text-xs text-center mt-4">Selecione o servidor e a base.</p>';
            return;
        }

        const targetSchema = (schemaName && schemaName !== '') ? schemaName : 'all';
        dmTablesList.innerHTML = '<p class="text-slate-400 text-xs text-center animate-pulse py-4">Carregando tabelas...</p>';

        try {
            const response = await fetch(`/api/tables/${encodeURIComponent(serverId)}/${encodeURIComponent(dbName)}/${encodeURIComponent(targetSchema)}`);
            const tables = await response.json();
            if (tables.error) throw new Error(tables.error);

            if (!Array.isArray(tables) || tables.length === 0) {
                dmTablesList.innerHTML = '<p class="text-slate-500 text-xs text-center mt-4">Nenhuma tabela encontrada neste schema.</p>';
                return;
            }

            dmTablesList.innerHTML = `
                <div class="flex items-center justify-between pb-2 mb-2 border-b border-slate-700/50 px-1">
                    <label class="flex items-center space-x-2 cursor-pointer text-xs font-semibold text-slate-300 select-none">
                        <input type="checkbox" id="dm_select_all_tables" class="rounded text-blue-500 bg-slate-700/60 border-gray-500">
                        <span>Selecionar Todas (${tables.length})</span>
                    </label>
                    <span class="text-[11px] text-cyan-400" id="dm_selected_count">0 selecionada(s)</span>
                </div>
                <div class="space-y-1" id="dm_table_items_container"></div>
            `;

            const container = document.getElementById('dm_table_items_container');
            const selectAllCb = document.getElementById('dm_select_all_tables');
            const countLabel = document.getElementById('dm_selected_count');

            function updateSelectedCount() {
                const checkedCount = container.querySelectorAll('.dm-table-checkbox:checked').length;
                if (countLabel) countLabel.textContent = `${checkedCount} de ${tables.length} selecionada(s)`;
                if (selectAllCb) {
                    selectAllCb.checked = checkedCount === tables.length && tables.length > 0;
                    selectAllCb.indeterminate = checkedCount > 0 && checkedCount < tables.length;
                }
            }

            tables.forEach(table => {
                const div = document.createElement('div');
                div.className = 'flex items-center space-x-2 hover:bg-slate-800/60 p-1.5 rounded transition-colors';
                const safeId = 'tbl_' + String(table).replace(/[^a-zA-Z0-9_-]/g, '_');
                div.innerHTML = `
                    <input type="checkbox" name="selected_tables" value="${escapeHtml(table)}" id="${safeId}" class="dm-table-checkbox rounded text-blue-500 bg-slate-700/60 border-gray-500">
                    <label for="${safeId}" class="text-xs text-slate-200 cursor-pointer w-full select-none truncate" title="${escapeHtml(table)}">${escapeHtml(table)}</label>
                `;
                container.appendChild(div);
            });

            container.addEventListener('change', (e) => {
                if (e.target.classList.contains('dm-table-checkbox')) {
                    updateSelectedCount();
                }
            });

            if (selectAllCb) {
                selectAllCb.addEventListener('change', () => {
                    const shouldCheck = selectAllCb.checked;
                    container.querySelectorAll('.dm-table-checkbox').forEach(cb => {
                        cb.checked = shouldCheck;
                    });
                    updateSelectedCount();
                });
            }

            updateSelectedCount();
        } catch (e) {
            dmTablesList.innerHTML = `<p class="text-red-400 text-xs text-center py-4">Erro ao carregar tabelas: ${escapeHtml(e.message)}</p>`;
        }
    }

    if (dmSourceServer && dmSourceDb) {
        dmSourceServer.addEventListener('change', async () => {
            updateConnectionPanel('dm_source', dmSourceServer);
            const serverId = dmSourceServer.value;

            dmSourceDb.innerHTML = '<option class="text-slate-400" value="" disabled selected>Carregando...</option>';
            dmSourceDb.disabled = true;
            if (dmSourceSchema) {
                dmSourceSchema.innerHTML = '<option value="" disabled selected>Selecione um banco...</option>';
                dmSourceSchema.disabled = true;
            }
            if (dmTablesList) dmTablesList.innerHTML = '<p class="text-slate-500 text-xs text-center mt-4">Selecione um banco de dados.</p>';

            if (!serverId) {
                dmSourceDb.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione um servidor primeiro</option>';
                return;
            }

            try {
                const response = await fetch(`/api/databases/${encodeURIComponent(serverId)}`);
                const dbs = await response.json();
                if (dbs.error) throw new Error(dbs.error);

                dmSourceDb.innerHTML = '<option value="" disabled selected>Selecione a base de dados</option>';
                dbs.forEach(db => dmSourceDb.add(new Option(db, db)));
                dmSourceDb.disabled = false;

                const indicator = document.getElementById('dm_source_status_indicator');
                const statusText = document.getElementById('dm_source_status_text');
                if (indicator && statusText) {
                    indicator.className = "w-2 h-2 rounded-full bg-emerald-500 shadow-[0_0_8px_rgba(16,185,129,0.8)]";
                    statusText.textContent = "ONLINE";
                    statusText.className = "text-[10px] font-medium text-cyan-400 uppercase tracking-wider";
                }
            } catch (error) {
                dmSourceDb.innerHTML = '<option class="text-red-400" value="" disabled selected>Erro ao carregar</option>';
                const indicator = document.getElementById('dm_source_status_indicator');
                const statusText = document.getElementById('dm_source_status_text');
                if (indicator && statusText) {
                    indicator.className = "w-2 h-2 rounded-full bg-red-500";
                    statusText.textContent = "ERRO";
                    statusText.className = "text-[10px] font-medium text-red-500 uppercase tracking-wider";
                }
            }
        });

        dmSourceDb.addEventListener('change', async () => {
            const serverId = dmSourceServer.value;
            const dbName = dmSourceDb.value;
            const schemasDiv = document.getElementById('dm_schemas_div');
            if (schemasDiv) schemasDiv.classList.remove('hidden');

            if (!serverId || !dbName) {
                if (dmSourceSchema) {
                    dmSourceSchema.innerHTML = '<option value="" disabled selected>Selecione um banco...</option>';
                    dmSourceSchema.disabled = true;
                }
                if (dmTablesList) dmTablesList.innerHTML = '<p class="text-slate-500 text-xs text-center mt-4">Selecione um banco de dados.</p>';
                return;
            }

            if (dmSourceSchema) {
                dmSourceSchema.innerHTML = '<option class="text-slate-400" value="" disabled selected>Carregando schemas...</option>';
                dmSourceSchema.disabled = true;
            }
            if (dmTablesList) dmTablesList.innerHTML = '<p class="text-slate-400 text-xs text-center animate-pulse py-4">Carregando schemas e tabelas...</p>';

            try {
                const response = await fetch(`/api/schemas/${encodeURIComponent(serverId)}/${encodeURIComponent(dbName)}`);
                const schemas = await response.json();
                if (schemas.error) throw new Error(schemas.error);

                if (!Array.isArray(schemas) || schemas.length === 0) {
                    if (dmSourceSchema) {
                        dmSourceSchema.innerHTML = '<option value="" selected>Todos (Padrão)</option>';
                        dmSourceSchema.disabled = false;
                    }
                    loadTablesForSchema(serverId, dbName, 'all');
                    return;
                }

                if (dmSourceSchema) {
                    dmSourceSchema.innerHTML = '';
                    if (schemas.length > 1) {
                        dmSourceSchema.add(new Option('Todos os Schemas', 'all'));
                    }
                    schemas.forEach(schema => dmSourceSchema.add(new Option(schema, schema)));

                    // Auto-seleciona 'public' se presente, ou o primeiro schema disponível
                    let defaultSchema = schemas[0];
                    if (schemas.includes('public')) {
                        defaultSchema = 'public';
                    }
                    dmSourceSchema.value = defaultSchema;
                    dmSourceSchema.disabled = false;

                    // Carrega imediatamente as tabelas do schema selecionado
                    loadTablesForSchema(serverId, dbName, dmSourceSchema.value);
                }
            } catch (e) {
                if (dmSourceSchema) {
                    dmSourceSchema.innerHTML = `<option class="text-red-400" value="" disabled selected>Erro ao carregar schemas</option>`;
                }
                if (dmTablesList) {
                    dmTablesList.innerHTML = `<p class="text-red-400 text-xs text-center py-4">Erro ao carregar schemas: ${escapeHtml(e.message)}</p>`;
                }
            }
        });

        if (dmSourceSchema) {
            dmSourceSchema.addEventListener('change', () => {
                loadTablesForSchema(dmSourceServer.value, dmSourceDb.value, dmSourceSchema.value);
            });
        }
    }

    if (dmDestServer) {
        dmDestServer.addEventListener('change', () => {
            updateConnectionPanel('dm_dest', dmDestServer);
            fetch(`/api/databases/${encodeURIComponent(dmDestServer.value)}`).then(r => {
                const indicator = document.getElementById('dm_dest_status_indicator');
                const statusText = document.getElementById('dm_dest_status_text');
                if (r.ok) {
                    if (indicator) indicator.className = "w-2 h-2 rounded-full bg-emerald-500 shadow-[0_0_8px_rgba(16,185,129,0.8)]";
                    if (statusText) { statusText.textContent = "ONLINE"; statusText.className = "text-[10px] font-medium text-cyan-400 uppercase tracking-wider"; }
                } else throw new Error('Failed');
            }).catch(() => {
                const indicator = document.getElementById('dm_dest_status_indicator');
                const statusText = document.getElementById('dm_dest_status_text');
                if (indicator) indicator.className = "w-2 h-2 rounded-full bg-red-500";
                if (statusText) { statusText.textContent = "ERRO"; statusText.className = "text-[10px] font-medium text-red-500 uppercase tracking-wider"; }
            });
        });
    }

    if (dmAnalyzeBtn) {
        dmAnalyzeBtn.addEventListener('click', async () => {
            const root = document.getElementById('dm_tree_root');
            const container = document.getElementById('dm_object_tree_container');
            if (!dmSourceServer.value || !dmSourceDb.value) return window.showToast && window.showToast('Selecione o servidor e banco de origem.', 'error');

            const originalText = dmAnalyzeBtn.innerHTML;
            dmAnalyzeBtn.disabled = true;
            dmAnalyzeBtn.innerHTML = '<svg class="animate-spin h-5 w-5 mr-2" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg> Analisando...';
            if (root) root.innerHTML = '';
            if (dmValidateBtn) dmValidateBtn.classList.add('hidden');

            try {
                const response = await fetch('/data_migration/api/analyze_migration_schema', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ 
                        source_server_id: dmSourceServer.value, 
                        source_database_name: dmSourceDb.value,
                        source_schema: dmSourceSchema ? dmSourceSchema.value : null
                    })
                });
                const data = await response.json();
                if (data.status !== 'success') throw new Error(data.message);
                currentMigrationSchema = data.schema;

                if (root) {
                    data.schema.forEach((item) => {
                        const li = document.createElement('li');
                        li.className = "bg-slate-800/80 hover:bg-gray-750 transition-colors";
                        let tableStatusBadge = item.status === 'Auto-Rename' ? `<span class="ml-2 px-1.5 py-0.5 rounded text-[10px] font-bold bg-blue-900/50 text-blue-400 border border-blue-700/50">Auto-Rename</span>` : '';
                        const header = document.createElement('div');
                        header.className = "flex items-center p-3 gap-3 cursor-pointer group";
                        header.innerHTML = `<button type="button" class="text-slate-500 dm-tree-expand-btn"><svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"></path></svg></button><input type="checkbox" ${item.checked ? 'checked' : ''} class="w-4 h-4 text-emerald-600 bg-slate-800/60 border-slate-700/30 rounded focus:ring-emerald-500"><div class="flex-grow flex items-center gap-2"><span class="text-sm font-medium text-slate-200">${item.name}</span><svg class="w-4 h-4 text-gray-600" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M17 8l4 4m0 0l-4 4m4-4H3"></path></svg><input type="text" value="${item.dest_name}" class="bg-gray-900 border border-slate-700/30 rounded px-2 py-1 text-xs text-cyan-400 w-48" placeholder="Nome Destino">${tableStatusBadge}</div>`;
                        const details = document.createElement('ul');
                        details.className = "hidden pl-12 pr-4 pb-3 space-y-1 border-l-2 border-slate-700/30 ml-5";
                        item.columns.forEach(col => {
                            const colLi = document.createElement('li');
                            colLi.className = "flex items-center justify-between text-xs py-1 border-b border-slate-700/30/30 last:border-0";
                            colLi.id = `col-${item.name}-${col.name}`.replace(/[^a-zA-Z0-9-_]/g, '_');
                            let statusClass = col.status === 'Match' ? 'text-cyan-400' : 'text-yellow-500';
                            colLi.innerHTML = `<div class="flex items-center gap-2 text-slate-400"><span class="text-slate-500">↳</span><span>${col.name} <span class="text-slate-500">(${col.type})</span></span></div><div class="flex items-center gap-2"><span class="text-[10px] font-bold uppercase ${statusClass} border border-slate-700/30 px-1 rounded">${col.status}</span><span class="text-slate-300 font-mono">${col.dest_name} <span class="text-slate-500">(${col.dest_type})</span></span></div>`;
                            details.appendChild(colLi);
                        });
                        header.querySelector('.dm-tree-expand-btn').addEventListener('click', (e) => {
                            e.stopPropagation();
                            details.classList.toggle('hidden');
                            e.currentTarget.classList.toggle('rotate-90');
                        });
                        li.appendChild(header);
                        li.appendChild(details);
                        root.appendChild(li);
                    });
                }
                if (container) container.classList.remove('hidden');
                if (window.showToast) window.showToast('Análise de schema concluída.', 'success');
                if (dmValidateBtn) dmValidateBtn.classList.remove('hidden');
            } catch (error) { if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error'); }
            finally { dmAnalyzeBtn.disabled = false; dmAnalyzeBtn.innerHTML = originalText; }
        });
    }

    if (dmValidateBtn) {
        dmValidateBtn.addEventListener('click', async () => {
            if (!dmDestServer.value || !document.getElementById('dm_new_db_name').value) return window.showToast && window.showToast('Configure o destino para validar.', 'error');
            const originalText = dmValidateBtn.innerHTML;
            dmValidateBtn.disabled = true;
            dmValidateBtn.innerHTML = 'Validando...';

            const aiTypeMapping = {};
            currentMigrationSchema.forEach(table => table.columns.forEach(col => aiTypeMapping[`${table.name}.${col.name}`] = col.dest_type));

            try {
                const response = await fetch('/data_migration/api/validate_ai_mapping', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ source_server_id: dmSourceServer.value, source_database_name: dmSourceDb.value, destination_server_id: dmDestServer.value, new_db_name: document.getElementById('dm_new_db_name').value, ai_type_mapping: aiTypeMapping })
                });
                const data = await response.json();
                if (data.status !== 'success') throw new Error(data.message);
                Object.entries(data.validation).forEach(([key, result]) => {
                    const [tableName, colName] = key.split('.');
                    const li = document.getElementById(`col-${tableName}-${colName}`.replace(/[^a-zA-Z0-9-_]/g, '_'));
                    if (li) {
                        const container = li.querySelector('.flex.items-center.gap-2');
                        if (result.valid) {
                            if (result.corrected) container.insertAdjacentHTML('beforeend', `<span class="text-yellow-400 ml-2" title="Correção Automática">⚠️</span>`);
                            else container.insertAdjacentHTML('beforeend', `<span class="text-cyan-400 ml-2">✅</span>`);
                        } else container.insertAdjacentHTML('beforeend', `<span class="text-red-400 ml-2" title="Erro: ${result.error}">❌</span>`);
                    }
                });
                if (window.showToast) window.showToast('Validação concluída.', 'success');
            } catch (error) { if (window.showToast) window.showToast(`Erro na validação: ${error.message}`, 'error'); }
            finally { dmValidateBtn.disabled = false; dmValidateBtn.innerHTML = originalText; }
        });
    }

    if (dataMigrationForm) {
        dataMigrationForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            const btn = document.getElementById('startDataMigrationBtn');
            btn.disabled = true;
            btn.textContent = 'Iniciando...';
            try {
                const response = await fetch('/data_migration/start_data_migration', { method: 'POST', body: new FormData(dataMigrationForm) });
                const result = await response.json();
                if (!response.ok) throw new Error(result.message || 'Erro no servidor.');
                if (window.showToast) window.showToast(result.message, 'success');
                dataMigrationForm.reset();
                const newMigrationEntry = { ...result.migration_details, status: 'Pending', percentage: 0 };
                window.migrationsData = window.migrationsData || [];
                window.migrationsData.unshift(newMigrationEntry);
                if (window.renderDataMigrationsTable) window.renderDataMigrationsTable();
                if (window.renderMigrationsTable) window.renderMigrationsTable(); // Se quiser atualizar a outra aba também
                if (window.monitorBackupProgress) window.monitorBackupProgress(result.migration_details.task_id);
            } catch (error) { if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error'); }
            finally { btn.disabled = false; btn.textContent = 'Iniciar Migração'; }
        });
    }

    window.renderDataMigrationsTable(); // Auto-render at launch if cache exists
});