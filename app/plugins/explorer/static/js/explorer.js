document.addEventListener('DOMContentLoaded', function () {
    const explorerModal = document.getElementById('explorer-modal');
    const closeExplorerModalBtn = document.getElementById('close-explorer-modal');
    const statusText = document.getElementById('explorer-status-text');
    const stopExplorerBtn = document.getElementById('stop-explorer-btn');
    const tablesList = document.getElementById('explorer-tables-list');
    const tableSearch = document.getElementById('explorer-table-search');
    const currentTableSpan = document.getElementById('explorer-current-table');
    const thead = document.getElementById('explorer-thead');
    const tbody = document.getElementById('explorer-tbody');
    const restoreTableBtn = document.getElementById('explorer-restore-table-btn');
    const restoreRowsBtn = document.getElementById('explorer-restore-rows-btn');

    const restoreTableModal = document.getElementById('explorer-restore-modal');
    const closeRestoreTableModalBtn = document.getElementById('close-explorer-restore-modal');
    const restoreTableForm = document.getElementById('explorerRestoreForm');
    
    const restoreRowsModal = document.getElementById('explorer-restore-rows-modal');
    const closeRestoreRowsModalBtn = document.getElementById('close-explorer-restore-rows-modal');
    const restoreRowsForm = document.getElementById('explorerRestoreRowsForm');

    let currentExplorerId = null;
    let statusInterval = null;
    let allTables = [];
    let currentSchema = null;
    let currentTable = null;

    window.activeExplorersData = typeof active_explorers !== 'undefined' ? active_explorers : (window.activeExplorersData || []);

    window.renderActiveExplorersTable = function () {
        const activeExplorersTableBody = document.getElementById('activeExplorersTableBody');
        if (!activeExplorersTableBody) return;

        if (!window.activeExplorersData || window.activeExplorersData.length === 0) {
            const hasJinjaRows = activeExplorersTableBody.querySelectorAll('tr').length > 0 && !activeExplorersTableBody.innerHTML.includes('Nenhuma sessão');
            if (!hasJinjaRows) {
                activeExplorersTableBody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-slate-500">Nenhuma sessão de exploração ativa.</td></tr>`;
            }
            return;
        }

        activeExplorersTableBody.innerHTML = '';
        window.activeExplorersData.forEach(exp => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';
            
            let statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">${exp.status}</span>`;
            if (exp.status === 'Ready') {
                statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-900/50 text-emerald-400 border border-emerald-700/50">Ready</span>`;
            } else if (exp.status === 'Failed' || exp.status === 'Terminated') {
                statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50">${exp.status}</span>`;
            } else {
                statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-yellow-900/50 text-yellow-400 border border-yellow-700/50 animate-pulse">${exp.status}</span>`;
            }

            row.innerHTML = `
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${exp.created_at}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm">${statusBadge}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 font-mono text-xs">${exp.temp_db_name}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${exp.expires_at}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm">
                    ${exp.status === 'Ready' ? `<button class="text-purple-400 hover:text-purple-300 font-bold uppercase text-xs transition-colors open-explorer-ui-btn" data-explorer-id="${exp.id}">Acessar Banco</button>` : ''}
                    ${exp.status !== 'Terminated' ? `<button class="ml-3 text-red-400 hover:text-red-300 font-bold uppercase text-xs transition-colors stop-explorer-list-btn" data-explorer-id="${exp.id}">Encerrar</button>` : ''}
                </td>
            `;
            activeExplorersTableBody.appendChild(row);
        });
    };

    window.openExplorerSessionModal = function(id) {
        currentExplorerId = id;
        currentSchema = null;
        currentTable = null;
        allTables = [];
        
        if (explorerModal) explorerModal.classList.remove('hidden');
        if (statusText) statusText.innerHTML = 'Status: <span class="text-yellow-400 animate-pulse">Conectando...</span>';
        if (stopExplorerBtn) stopExplorerBtn.classList.add('hidden');
        if (restoreTableBtn) restoreTableBtn.classList.add('hidden');
        if (restoreRowsBtn) restoreRowsBtn.classList.add('hidden');
        if (currentTableSpan) currentTableSpan.textContent = 'Selecione uma tabela';
        if (tablesList) tablesList.innerHTML = '';
        if (tableSearch) tableSearch.value = '';
        if (thead) thead.innerHTML = '';
        if (tbody) tbody.innerHTML = '';

        checkStatus();
        if (statusInterval) clearInterval(statusInterval);
        statusInterval = setInterval(checkStatus, 3000);
    };

    window.stopExplorerSession = async function(id) {
        if (!confirm('Deseja realmente encerrar esta sessão e excluir o banco temporário?')) return;
        try {
            const res = await fetch(`/explorer/api/stop/${id}`, { method: 'POST' });
            const data = await res.json();
            if (data.status === 'success') {
                if (window.showToast) window.showToast('Sessão encerrada.', 'success');
                
                if (window.activeExplorersData) {
                    const index = window.activeExplorersData.findIndex(e => e.id === id);
                    if (index !== -1) {
                        window.activeExplorersData[index].status = 'Terminated';
                        window.renderActiveExplorersTable();
                    }
                } else {
                    setTimeout(() => location.reload(), 1000);
                }
            } else {
                if (window.showToast) window.showToast(data.message, 'error');
            }
        } catch(e) {
            if (window.showToast) window.showToast(`Erro: ${e.message}`, 'error');
        }
    };

    async function checkStatus() {
        if (!currentExplorerId) return;
        try {
            const res = await fetch(`/explorer/api/status/${currentExplorerId}`);
            const data = await res.json();
            
            if (!statusText) return;

            if (data.status === 'Ready') {
                clearInterval(statusInterval);
                statusText.innerHTML = `Status: <span class="text-emerald-400 font-bold">Pronto</span> (Expira em: ${data.expires_at})`;
                if (stopExplorerBtn) stopExplorerBtn.classList.remove('hidden');
                loadTables();
            } else if (data.status === 'Failed' || data.status === 'Terminated') {
                clearInterval(statusInterval);
                statusText.innerHTML = `Status: <span class="text-red-400 font-bold">${data.status}</span>`;
                if (tablesList) tablesList.innerHTML = '<div class="text-xs text-red-400 p-2">Sessão encerrada ou com falha.</div>';
                if (stopExplorerBtn) stopExplorerBtn.classList.add('hidden');
            } else {
                statusText.innerHTML = `Status: <span class="text-yellow-400 animate-pulse">${data.status}...</span>`;
            }
        } catch (e) {
            console.error("Erro ao verificar status:", e);
        }
    }

    window.createExplorerSession = async function(backupId, backupPath = null, serverId = null) {
        try {
            const response = await fetch('/explorer/api/start', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ backup_id: backupId, backup_path: backupPath, server_id: serverId })
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.message || 'Erro ao iniciar exploração.');
            
            if (window.showToast) window.showToast(result.message, 'success');
            
            if (result.explorer_details && window.activeExplorersData) {
                window.activeExplorersData.unshift(result.explorer_details);
                if (window.renderActiveExplorersTable) window.renderActiveExplorersTable();
                if (window.monitorBackupProgress) window.monitorBackupProgress(result.explorer_details.task_id);
                
                window.openExplorerSessionModal(result.explorer_details.id);
            } else {
                setTimeout(() => location.reload(), 1500);
            }
        } catch (error) {
            if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
        }
    };

    async function loadTables() {
        if (!tablesList) return;
        tablesList.innerHTML = '<div class="text-xs text-slate-400 p-2 animate-pulse">Carregando tabelas...</div>';
        try {
            const res = await fetch(`/explorer/api/tables/${currentExplorerId}`);
            const data = await res.json();
            if (data.status !== 'success') throw new Error(data.message);
            
            allTables = data.tables;
            renderTables();
        } catch(err) {
            tablesList.innerHTML = `<div class="text-xs text-red-400 p-2">Erro: ${err.message}</div>`;
        }
    }

    function renderTables(filter = '') {
        if (!tablesList) return;
        tablesList.innerHTML = '';
        const filtered = allTables.filter(t => t.table.toLowerCase().includes(filter.toLowerCase()));
        
        if (filtered.length === 0) {
            tablesList.innerHTML = '<div class="text-xs text-slate-500 p-2">Nenhuma tabela encontrada.</div>';
            return;
        }

        filtered.forEach(t => {
            const div = document.createElement('div');
            div.className = 'p-2 hover:bg-slate-800 cursor-pointer text-xs text-slate-300 rounded flex justify-between items-center explorer-table-item transition-colors';
            div.dataset.schema = t.schema;
            div.dataset.table = t.table;
            div.innerHTML = `
                <span class="truncate" title="${t.schema}.${t.table}">${t.schema}.${t.table}</span>
                <span class="text-slate-500 text-[10px] ml-2">${t.rows} linhas</span>
            `;
            tablesList.appendChild(div);
        });
    }

    if (tableSearch) {
        tableSearch.addEventListener('input', (e) => {
            renderTables(e.target.value);
        });
    }

    if (tablesList) {
        tablesList.addEventListener('click', async (e) => {
            const item = e.target.closest('.explorer-table-item');
            if (!item) return;

            document.querySelectorAll('.explorer-table-item').forEach(el => el.classList.remove('bg-purple-900/50', 'text-white'));
            item.classList.add('bg-purple-900/50', 'text-white');

            currentSchema = item.dataset.schema;
            currentTable = item.dataset.table;
            if (currentTableSpan) currentTableSpan.textContent = `${currentSchema}.${currentTable}`;
            
            if (restoreTableBtn) restoreTableBtn.classList.remove('hidden');
            if (restoreRowsBtn) restoreRowsBtn.classList.remove('hidden');

            if (thead) thead.innerHTML = '<tr><th class="p-2 text-slate-400 text-xs text-center animate-pulse">Carregando preview...</th></tr>';
            if (tbody) tbody.innerHTML = '';

            try {
                const res = await fetch(`/explorer/api/preview/${currentExplorerId}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ schema: currentSchema, table: currentTable })
                });
                const data = await res.json();
                
                if (data.status !== 'success') throw new Error(data.message || data.error);

                let headHtml = '<tr>';
                data.columns.forEach(c => { headHtml += `<th class="px-4 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">${c}</th>`; });
                headHtml += `<th class="px-4 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">Ações</th></tr>`;
                thead.innerHTML = headHtml;

                let bodyHtml = '';
                if (data.rows.length === 0) {
                    bodyHtml = `<tr><td colspan="${data.columns.length + 1}" class="text-center p-4 text-slate-500">Tabela vazia.</td></tr>`;
                } else {
                    data.rows.forEach(row => {
                        bodyHtml += '<tr class="hover:bg-slate-800/60/30 transition-colors">';
                        row.forEach(cell => {
                            const val = cell === null ? '<span class="text-slate-600 italic">NULL</span>' : cell;
                            bodyHtml += `<td class="px-4 py-2 whitespace-nowrap text-sm text-slate-300 border-r border-slate-700/30 last:border-0"><div class="truncate max-w-[200px]" title="${val}">${val}</div></td>`;
                        });
                        const firstCol = data.columns[0];
                        const firstVal = row[0];
                        const safeVal = String(firstVal).replace(/'/g, "\\'");
                        bodyHtml += `<td class="px-4 py-2 whitespace-nowrap text-sm text-slate-300 border-r border-slate-700/30 last:border-0">
                            <button class="text-blue-400 hover:text-blue-300 hover:underline restore-single-row-btn" data-condition="${firstCol} = '${safeVal}'">Restaurar</button>
                        </td></tr>`;
                    });
                }
                tbody.innerHTML = bodyHtml;

            } catch(err) {
                thead.innerHTML = '';
                tbody.innerHTML = `<tr><td class="text-center p-4 text-red-400">Erro: ${err.message}</td></tr>`;
            }
        });
    }

    if (tbody) {
        tbody.addEventListener('click', (e) => {
            if (e.target.classList.contains('restore-single-row-btn')) {
                e.preventDefault();
                const condition = e.target.dataset.condition;
                
                document.getElementById('exp-rows-table-name').textContent = `${currentSchema}.${currentTable}`;
                document.getElementById('exp-rows-explorer-id').value = currentExplorerId;
                document.getElementById('exp-rows-schema').value = currentSchema;
                document.getElementById('exp-rows-table').value = currentTable;
                document.getElementById('exp-rows-condition').value = condition;

                const serverSelect = document.getElementById('exp-rows-server');
                populateServerSelect(serverSelect);
                document.getElementById('exp-rows-db').innerHTML = '<option value="" disabled selected>Selecione o servidor primeiro</option>';
                document.getElementById('exp-rows-db').disabled = true;

                if (restoreRowsModal) restoreRowsModal.classList.remove('hidden');
            }
        });
    }

    if (closeExplorerModalBtn) {
        closeExplorerModalBtn.addEventListener('click', () => {
            if (explorerModal) explorerModal.classList.add('hidden');
            if (statusInterval) clearInterval(statusInterval);
        });
    }

    if (stopExplorerBtn) {
        stopExplorerBtn.addEventListener('click', () => window.stopExplorerSession(currentExplorerId));
    }
    
    function populateServerSelect(selectElement) {
        if (!selectElement) return;
        selectElement.innerHTML = '<option value="" disabled selected>Selecione um servidor de destino</option>';
        Object.values(window.serversData).forEach(s => {
            selectElement.add(new Option(s.name, s.id));
        });
    }

    if (restoreTableBtn && restoreTableModal) {
        restoreTableBtn.addEventListener('click', () => {
            if (!currentSchema || !currentTable) return;
            document.getElementById('exp-res-table-name').textContent = `${currentSchema}.${currentTable}`;
            document.getElementById('exp-res-explorer-id').value = currentExplorerId;
            document.getElementById('exp-res-schema').value = currentSchema;
            document.getElementById('exp-res-table').value = currentTable;
            document.getElementById('exp-res-target-table').value = currentTable;
            document.getElementById('exp-res-rename-div').classList.add('hidden');

            const serverSelect = document.getElementById('exp-res-server');
            populateServerSelect(serverSelect);
            document.getElementById('exp-res-db').innerHTML = '<option value="" disabled selected>Selecione o servidor primeiro</option>';
            document.getElementById('exp-res-db').disabled = true;

            restoreTableModal.classList.remove('hidden');
        });
    }

    if (closeRestoreTableModalBtn) {
        closeRestoreTableModalBtn.addEventListener('click', () => restoreTableModal.classList.add('hidden'));
    }

    const expResServer = document.getElementById('exp-res-server');
    const expResDb = document.getElementById('exp-res-db');

    if (expResServer) {
        expResServer.addEventListener('change', async () => {
            if (window.populateDbDropdown) {
                window.populateDbDropdown(expResServer, expResDb);
            }
        });
    }

    if (expResDb) {
        expResDb.addEventListener('change', async () => {
            const serverId = expResServer.value;
            const dbName = expResDb.value;
            const schema = currentSchema;
            const table = currentTable;

            try {
                const res = await fetch('/api/check_table_exists', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ server_id: serverId, db_name: dbName, schema: schema, table: table })
                });
                const data = await res.json();
                const renameDiv = document.getElementById('exp-res-rename-div');
                const targetInput = document.getElementById('exp-res-target-table');

                if (data.status === 'success' && data.exists) {
                    renameDiv.classList.remove('hidden');
                    targetInput.value = `${table}_restored_${Math.floor(Date.now() / 1000)}`;
                } else {
                    renameDiv.classList.add('hidden');
                    targetInput.value = table;
                }
            } catch (e) {
                console.error("Erro ao verificar se tabela existe", e);
            }
        });
    }

    if (restoreTableForm) {
        restoreTableForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const btn = restoreTableForm.querySelector('button[type="submit"]');
            btn.disabled = true;
            btn.textContent = 'Iniciando...';

            const formData = new FormData(restoreTableForm);
            const payload = Object.fromEntries(formData.entries());

            try {
                const response = await fetch('/explorer/api/restore_table', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.message || 'Erro no servidor');

                if (window.showToast) window.showToast(result.message, 'success');
                restoreTableModal.classList.add('hidden');
                
                setTimeout(() => window.location.href = '/?tab=restore', 2000);
            } catch (err) {
                if (window.showToast) window.showToast(`Erro: ${err.message}`, 'error');
                btn.disabled = false;
                btn.textContent = 'Iniciar Restore';
            }
        });
    }

    if (restoreRowsBtn && restoreRowsModal) {
        restoreRowsBtn.addEventListener('click', () => {
            if (!currentSchema || !currentTable) return;
            document.getElementById('exp-rows-table-name').textContent = `${currentSchema}.${currentTable}`;
            document.getElementById('exp-rows-explorer-id').value = currentExplorerId;
            document.getElementById('exp-rows-schema').value = currentSchema;
            document.getElementById('exp-rows-table').value = currentTable;
            document.getElementById('exp-rows-condition').value = '';

            const serverSelect = document.getElementById('exp-rows-server');
            populateServerSelect(serverSelect);
            document.getElementById('exp-rows-db').innerHTML = '<option value="" disabled selected>Selecione o servidor primeiro</option>';
            document.getElementById('exp-rows-db').disabled = true;

            restoreRowsModal.classList.remove('hidden');
        });
    }

    if (closeRestoreRowsModalBtn) {
        closeRestoreRowsModalBtn.addEventListener('click', () => restoreRowsModal.classList.add('hidden'));
    }

    const expRowsServer = document.getElementById('exp-rows-server');
    const expRowsDb = document.getElementById('exp-rows-db');

    if (expRowsServer) {
        expRowsServer.addEventListener('change', async () => {
            if (window.populateDbDropdown) {
                window.populateDbDropdown(expRowsServer, expRowsDb);
            }
        });
    }

    if (restoreRowsForm) {
        restoreRowsForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const btn = restoreRowsForm.querySelector('button[type="submit"]');
            btn.disabled = true;
            btn.textContent = 'Iniciando...';
            if (window.showToast) window.showToast('Funcionalidade de restauro de linhas a ser implementada no Backend.', 'info');
            restoreRowsModal.classList.add('hidden');
            btn.disabled = false;
            btn.textContent = 'Iniciar Restore';
        });
    }

    // Modal de Montagem Manual (File Manager)
    const mountServerModal = document.getElementById('mount-server-modal');
    const mountServerSelect = document.getElementById('mount-server-select');
    const mountFilenameDisplay = document.getElementById('mount-filename-display');
    const confirmMountBtn = document.getElementById('confirm-mount-btn');
    const closeMountServerModal = document.getElementById('close-mount-server-modal');
    let currentMountPath = null;

    if (closeMountServerModal) {
        closeMountServerModal.addEventListener('click', () => {
            if (mountServerModal) mountServerModal.classList.add('hidden');
        });
    }

    if (confirmMountBtn) {
        confirmMountBtn.addEventListener('click', () => {
            const serverId = mountServerSelect.value;
            if (!serverId) { 
                if (window.showToast) window.showToast('Selecione um servidor.', 'error'); 
                return; 
            }
            if (mountServerModal) mountServerModal.classList.add('hidden');
            window.createExplorerSession(null, currentMountPath, serverId);
        });
    }

    window.openMountModal = function(path) {
        currentMountPath = path;
        if (mountFilenameDisplay) mountFilenameDisplay.textContent = path.split('/').pop();
        populateServerSelect(mountServerSelect);
        if (mountServerModal) mountServerModal.classList.remove('hidden');
    };

    document.body.addEventListener('click', (e) => {
        if (e.target.classList.contains('mount-file-btn')) {
            e.preventDefault();
            if (window.openMountModal) window.openMountModal(e.target.dataset.path);
        } else if (e.target.classList.contains('open-explorer-ui-btn')) {
            e.preventDefault();
            window.openExplorerSessionModal(e.target.dataset.explorerId);
        } else if (e.target.classList.contains('stop-explorer-list-btn')) {
            e.preventDefault();
            window.stopExplorerSession(e.target.dataset.explorerId);
        }
    });

    if (window.renderActiveExplorersTable) {
        window.renderActiveExplorersTable();
    }
});