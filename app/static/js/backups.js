document.addEventListener('DOMContentLoaded', function () {
    const backupsTableBody = document.querySelector('#backupsTable tbody');
    const explorerBackupsTableBody = document.querySelector('#explorerBackupsTable tbody');
    const restoresTableBody = document.getElementById('restoresTableBody');

    window.currentBackupPage = 1;

    // --- Lógica do Formulário de Backup ---
    const backupForm = document.getElementById('backupForm');
    const bkpServerSelect = document.getElementById('bkp_server_origem');
    const bkpDbSelect = document.getElementById('bkp_db_origem');
    const modeRadios = document.querySelectorAll('input[name="mode"]');
    const generateBackupBtn = document.getElementById('generateBackupBtn');
    const clearFormBtn = document.getElementById('clearFormBtn');

    function updateBackupTypeVisibility() {
        const backupTypeDiv = document.getElementById('bkp_backup_type_div');
        const backupTypeSelect = document.getElementById('bkp_backup_type');
        if (!bkpServerSelect || !backupTypeDiv) return;
        const serverId = bkpServerSelect.value;
        const server = window.serversData ? window.serversData[serverId] : null;
        if (!server) return;
        
        const isPostgres = server.db_type === 'postgres';
        const activeModeRadio = document.querySelector('input[name="mode"]:checked');
        const isPhysical = activeModeRadio && activeModeRadio.value === 'physical';
        
        if (isPostgres && isPhysical) {
            backupTypeDiv.classList.remove('hidden');
        } else {
            backupTypeDiv.classList.add('hidden');
            if (backupTypeSelect) backupTypeSelect.value = 'full';
        }
    }

    if (bkpServerSelect && bkpDbSelect) {
        bkpServerSelect.addEventListener('change', () => {
            if (window.updateUIForServerType) window.updateUIForServerType(bkpServerSelect.value, 'backup');
            if (window.populateDbDropdown) window.populateDbDropdown(bkpServerSelect, bkpDbSelect);
            updateBackupTypeVisibility();
        });
    }

    if (modeRadios) {
        modeRadios.forEach(radio => {
            radio.addEventListener('change', () => {
                const dbContainer = bkpDbSelect ? bkpDbSelect.closest('div') : null;
                
                if (radio.value === 'physical' || radio.value === 'wal') {
                    bkpDbSelect.innerHTML = '<option value="ALL">Todos (Cluster Completo)</option>';
                    bkpDbSelect.disabled = true;
                    if (dbContainer) dbContainer.classList.add('hidden');
                } else {
                    if (dbContainer) dbContainer.classList.remove('hidden');
                    if (window.populateDbDropdown && bkpServerSelect.value) {
                        window.populateDbDropdown(bkpServerSelect, bkpDbSelect);
                    } else {
                        bkpDbSelect.innerHTML = '<option value="" disabled selected>Selecione um servidor primeiro</option>';
                        bkpDbSelect.disabled = true;
                    }
                }
                updateBackupTypeVisibility();
            });
        });
    }

    if (backupForm && generateBackupBtn) {
        backupForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            generateBackupBtn.disabled = true;
            generateBackupBtn.textContent = 'Iniciando...';

            const formData = new FormData(backupForm);
            const data = Object.fromEntries(formData.entries());

            // Se o modo for físico ou wal, o select está oculto/desabilitado
            if (data.mode === 'physical' || data.mode === 'wal') {
                data.db_origem = 'ALL';
            }
            
            // Para SQL Server, extrai o modo do campo correto
            const server = window.serversData ? window.serversData[data.server_id] : null;
            if (server && server.db_type === 'sqlserver') {
                const sqlModeRadio = document.querySelector('input[name="sql_mode"]:checked');
                if (sqlModeRadio) {
                    data.mode = sqlModeRadio.value;
                }
            }
            
            const encryptionInput = backupForm.querySelector('input[name="encryption_enabled"]');
            const deduplicationInput = backupForm.querySelector('input[name="deduplication_enabled"]');
            const verifyBackupInput = backupForm.querySelector('input[name="verify_backup"]');
            data.encryption_enabled = encryptionInput ? encryptionInput.checked : false;
            data.deduplication_enabled = deduplicationInput ? deduplicationInput.checked : false;
            data.verify_backup = verifyBackupInput ? verifyBackupInput.checked : false;

            try {
                const url = window.BACKUPS_CREATE_URL || '/create_backup';
                const response = await fetch(url, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-Requested-With': 'XMLHttpRequest'
                    },
                    body: JSON.stringify(data)
                });
                
                const contentType = response.headers.get("content-type");
                if (!contentType || !contentType.includes("application/json")) {
                    const text = await response.text();
                    if (text.toLowerCase().includes("login") && text.toLowerCase().includes("<!doctype html>")) {
                        throw new Error("Sessão expirada. Recarregue a página e faça login novamente.");
                    }
                    console.error("Erro HTML:", text);
                    throw new Error("O servidor retornou um erro interno (HTML). Verifique os logs do servidor.");
                }
                
                const result = await response.json();

                if (!response.ok) throw new Error(result.message || 'Erro no servidor.');

                if (window.showToast) window.showToast('Processo de backup iniciado com sucesso!', 'success');
                
                const newBackupEntry = { ...result.backup_details, status: 'Pending' };
                window.backupsData.unshift(newBackupEntry);
                if (window.renderBackupsTable) window.renderBackupsTable();
                
                backupForm.reset();
                bkpDbSelect.innerHTML = '<option value="" disabled selected>Selecione um servidor primeiro</option>';
                bkpDbSelect.disabled = true;

                if (window.monitorBackupProgress) {
                    window.monitorBackupProgress(result.backup_details.task_id);
                }

                // HOOK: Avisa os plugins que um backup começou
                document.dispatchEvent(new CustomEvent('app:backupStarted', { detail: data }));
            } catch (error) {
                if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
            } finally {
                generateBackupBtn.disabled = false;
                generateBackupBtn.textContent = 'Gerar Backup';
            }
        });
    }

    if (clearFormBtn) {
        clearFormBtn.addEventListener('click', () => {
            backupForm.reset();
            bkpDbSelect.innerHTML = '<option value="" disabled selected>Selecione um servidor primeiro</option>';
            bkpDbSelect.disabled = true;
        });
    }

    // ============================================================================
    // FASE 3: LAZY LOADING DOS BACKUPS VIA API
    // ============================================================================
    const backupsTabBtn = document.getElementById('nav-backups');
    const explorerTabBtn = document.getElementById('nav-explorer');
    
    let isFetchingBackups = false;

    window.loadBackupsLazy = async function(page = 1, append = false) {
        if (isFetchingBackups) return;
        isFetchingBackups = true;
        
        const tbody = document.getElementById('backupsTable') ? document.querySelector('#backupsTable tbody') : null;

        if (tbody) {
            if (!append) {
                if (!window.backupsData || window.backupsData.length === 0) {
                    tbody.innerHTML = `
                        <tr>
                            <td colspan="10" class="text-center py-10 text-slate-400">
                                <svg class="animate-spin h-8 w-8 text-emerald-500 mx-auto mb-3" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg>
                                <p class="font-bold text-emerald-500">Carregando backups da API (Lazy Load)...</p>
                            </td>
                        </tr>`;
                }
            } else {
                const tr = document.createElement('tr');
                tr.id = "loading-more-backups";
                tr.innerHTML = '<td colspan="10" class="text-center py-4 text-slate-400"><svg class="animate-spin h-5 w-5 text-emerald-500 mx-auto" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg></td>';
                tbody.appendChild(tr);
            }
        }

        try {
            // Busca lotes de 50 registros com filtros
            const serverFilter = document.getElementById('backup-server-filter');
            const modeFilter = document.getElementById('backup-mode-filter');
            const statusFilter = document.getElementById('backup-status-filter');
            const searchInput = document.getElementById('backup-search');

            const serverVal = serverFilter ? serverFilter.value : 'all';
            const modeVal = modeFilter ? modeFilter.value : 'all';
            const statusVal = statusFilter ? statusFilter.value : 'all';
            const searchVal = searchInput ? searchInput.value : '';

            const safePage = encodeURIComponent(parseInt(page, 10) || 1);
            const response = await fetch(`/api/data/backups?page=${safePage}&per_page=50&server_id=${encodeURIComponent(serverVal)}&mode=${encodeURIComponent(modeVal)}&status=${encodeURIComponent(statusVal)}&search=${encodeURIComponent(searchVal)}`);
            const contentType = response.headers.get("content-type");
            if (!contentType || !contentType.includes("application/json")) {
                throw new Error("Sessão expirada ou rota de backups inoperante (Erro 404/500).");
            }
            const data = await response.json();
            
            if (!append) {
                window.backupsData = data.backups;
            } else {
                // Concatena as novas páginas aos dados existentes
                window.backupsData = window.backupsData.concat(data.backups);
            }
            
            window.currentBackupPage = data.current_page;
            
            // Recarrega as tabelas visuais
            if(window.renderBackupsTable) window.renderBackupsTable();
            if(window.renderExplorerBackupsTable) window.renderExplorerBackupsTable();

            // Atualiza o contador de total de registros exibidos
            const statsEl = document.getElementById('backups-stats');
            if (statsEl) {
                statsEl.textContent = `Mostrando ${window.backupsData.length} de ${data.total_items} backups`;
            }

            // Adiciona botão "Carregar Mais" se houverem mais páginas na API
            if (data.current_page < data.total_pages && tbody) {
                const tr = document.createElement('tr');
                tr.id = "load-more-backups-row";
                const remaining = data.total_items - window.backupsData.length;
                
                tr.innerHTML = `
                    <td colspan="10" class="text-center py-4 border-t border-slate-700/50">
                        <button type="button" class="px-6 py-2.5 bg-slate-800 hover:bg-slate-700 text-blue-400 rounded-lg border border-slate-600 text-sm font-bold transition-colors shadow-lg flex items-center justify-center mx-auto gap-2" onclick="window.loadBackupsLazy(${data.current_page + 1}, true)">
                            <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 9l-7 7-7-7"></path></svg>
                            Carregar Mais Backups (${remaining} restantes)
                        </button>
                    </td>`;
                tbody.appendChild(tr);
            }

        } catch (error) {
            console.error("Erro no Lazy Load de backups:", error);
            if (!append && tbody) tbody.innerHTML = '<tr><td colspan="10" class="text-center py-4 text-red-400">Erro ao carregar dados da API.</td></tr>';
        } finally {
            isFetchingBackups = false;
            const loader = document.getElementById('loading-more-backups');
            if (loader) loader.remove();
        }
    };

    window.renderExplorerBackupsTable = function () {
        if (!explorerBackupsTableBody) return;
        explorerBackupsTableBody.innerHTML = '';
        
        // Apenas backups com sucesso e não físicos (lógicos suportam mount efêmero direto)
        const availableBackups = window.backupsData.filter(b => b.status === 'Success' && b.backup_format !== 'physical');
        
        if (availableBackups.length === 0) {
            explorerBackupsTableBody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-slate-500">Nenhum backup compatível com exploração encontrado.</td></tr>`;
            return;
        }

        availableBackups.forEach(backup => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';
            row.innerHTML = `
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${backup.created_at}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${backup.server_name}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${backup.database_name}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-400" title="${backup.filename}"><div class="truncate max-w-[250px]">${backup.filename}</div></td>
                <td class="px-6 py-4 whitespace-nowrap text-sm"><button data-backup-id="${backup.id}" class="px-3 py-1 bg-purple-600 hover:bg-purple-500 text-white rounded text-xs font-bold shadow-lg transition-colors create-explorer-btn">Explorar Dados</button></td>
            `;
            explorerBackupsTableBody.appendChild(row);
        });
    };


    window.renderBackupsTable = function () {
        const tbody = document.querySelector('#backupsTable tbody');
        if (!tbody) return;
        tbody.innerHTML = '';
        const backupData = Array.isArray(window.backupsData) ? window.backupsData : [];
        if (backupData.length === 0) {
            tbody.innerHTML = `<tr><td colspan="10" class="text-center py-4 text-slate-500">Nenhum backup encontrado.</td></tr>`;
            return;
        }

        const table = document.getElementById('backupsTable');
        if (table) {
            const ths = table.querySelectorAll('thead th');
            ths.forEach((th, idx) => {
                if (window.isColVisible('backupsTable', idx)) th.classList.remove('col-hidden');
                else th.classList.add('col-hidden');
            });
        }

        backupData.forEach(backup => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';

            let statusBadge = '';
            if (backup.status === 'Success') statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-900/50 text-cyan-400 border border-emerald-700/50">Success</span>`;
            else if (backup.status === 'Failed') statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50">Failed</span>`;
            else if (backup.status === 'Paused') statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-yellow-900/50 text-yellow-400 border border-yellow-700/50 animate-pulse">Paused</span>`;
            else if (backup.status === 'Pending' || backup.status === 'Queued') statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-amber-900/50 text-amber-400 border border-amber-700/50 animate-pulse">Pending</span>`;
            else statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">${backup.status}</span>`;

            if (backup.error_details && (backup.error_details.includes('Retentativa') || backup.error_details.includes('IA'))) {
                statusBadge += `<span class="ml-2 text-purple-400 cursor-help" title="Recuperado automaticamente pela IA: ${backup.error_details.replace(/"/g, '&quot;')}"><svg class="w-4 h-4 inline" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19.428 15.428a2 2 0 00-1.022-.547l-2.384-.477a6 6 0 00-3.86.517l-.318.158a6 6 0 01-3.86.517L6.05 15.21a2 2 0 00-1.806.547M8 4h8l-1 1v5.172a2 2 0 00.586 1.414l5 5c1.26 1.26.367 3.414-1.415 3.414H4.828c-1.782 0-2.674-2.154-1.414-3.414l5-5A2 2 0 009 10.172V5L8 4z"></path></svg></span>`;
            }

            const modeBadge = window.getModeBadge ? window.getModeBadge(backup.mode) : backup.mode;
            let encryptionIcon = backup.encryption_enabled ? `<span title="Criptografado (AES-256)" class="text-cyan-400 ml-1"><svg class="w-3 h-3 inline" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z"></path></svg></span>` : '';
            let cloudIcon = (backup.cloud_storage_name && !backup.is_local) ? `<span title="Apenas na Nuvem (${backup.cloud_storage_name})" class="text-cyan-400 ml-1"><svg class="w-4 h-4 inline" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 15a4 4 0 004 4h9a5 5 0 10-.1-9.999 5.002 5.002 0 10-9.78 2.096A4.001 4.001 0 003 15z"></path></svg></span>` : '';
            let lockIcon = backup.is_immutable ? `<span title="Protegido contra exclusão até ${backup.immutable_until}" class="text-red-400 ml-1 cursor-help"><svg class="w-3 h-3 inline" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z"></path></svg></span>` : '';

            let logLink = `<span class="text-slate-500">N/A</span>`;
            if (backup.log_file) logLink = `<a href="/backup_details/${backup.id}" class="text-blue-400 hover:text-blue-300 hover:underline">Ver Detalhes</a>`;
            if (backup.status === 'Success') logLink += ` | <a href="#" data-backup-id="${backup.id}" data-is-local="${backup.is_local}" data-has-cloud="${!!backup.cloud_storage_name}" class="text-purple-400 hover:text-purple-300 download-backup-btn" title="Baixar Backup">Baixar</a>`;

            let actions = '';
            if (['Success', 'Failed'].includes(backup.status)) {
                actions = `<button data-task-type="backup" data-task-id="${backup.id}" class="text-xs text-cyan-400 hover:underline analyze-ai-btn">Analisar</button>`;
                if (backup.status === 'Success') actions += `<button data-backup-id="${backup.id}" class="ml-2 text-xs text-purple-400 hover:underline create-explorer-btn">Explorar</button>`;
                if (backup.status === 'Failed') {
                    actions += `<button data-backup-id="${backup.id}" class="ml-2 text-xs text-emerald-400 hover:underline mark-success-backup-btn" title="Alterar status para Sucesso">Marcar Sucesso</button>`;
                    actions += `<button data-task-type="backup" data-task-id="${backup.id}" class="ml-2 text-xs text-blue-400 hover:underline retry-backup-btn">Retentar</button>`;
                }
                actions += `<button data-backup-id="${backup.id}" class="ml-2 text-xs text-red-400 hover:underline delete-backup-btn">Excluir</button>`;
            } else if (backup.status === 'Running') {
                actions = `<button data-backup-id="${backup.id}" class="text-xs text-yellow-400 hover:underline pause-backup-btn">Pausar</button>`;
                actions += `<button data-backup-id="${backup.id}" class="ml-2 text-xs text-cyan-400 hover:underline view-upload-btn">Ver Upload</button>`;
                actions += `<button data-backup-id="${backup.id}" class="ml-2 text-xs text-red-400 hover:underline cancel-backup-btn">Cancelar</button>`;
            } else if (backup.status === 'Paused') {
                actions = `<button data-backup-id="${backup.id}" class="text-xs text-cyan-400 hover:underline resume-backup-btn">Retomar</button>`;
                actions += `<button data-backup-id="${backup.id}" class="ml-2 text-xs text-red-400 hover:underline cancel-backup-btn">Cancelar</button>`;
            } else {
                // Para status como Pending ou Queued
                actions = `<button data-backup-id="${backup.id}" class="text-xs text-red-400 hover:underline cancel-backup-btn">Cancelar</button>`;
            }

            const srvHost = backup.server_host || (window.serversData && window.serversData[backup.server_id] ? window.serversData[backup.server_id].host : '');
            const srvDisplay = `
                <div class="font-medium text-slate-200 truncate max-w-[150px]">${backup.server_name}</div>
                ${srvHost ? `<div class="text-[11px] text-slate-400 font-mono truncate max-w-[150px] flex items-center gap-1"><span class="w-1.5 h-1.5 rounded-full bg-emerald-400 inline-block flex-shrink-0"></span><span>${srvHost}</span></div>` : ''}
            `;

            row.innerHTML = `
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('backupsTable', 0) ? '' : 'col-hidden'}">${backup.created_at}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${window.isColVisible('backupsTable', 1) ? '' : 'col-hidden'}">${statusBadge}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('backupsTable', 2) ? '' : 'col-hidden'}" title="${backup.server_name}${srvHost ? ' (' + srvHost + ')' : ''}">${srvDisplay}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('backupsTable', 3) ? '' : 'col-hidden'}">${backup.database_name}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${window.isColVisible('backupsTable', 4) ? '' : 'col-hidden'}">${modeBadge}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-400 ${window.isColVisible('backupsTable', 5) ? '' : 'col-hidden'}">
                    <div class="flex items-center max-w-[150px]" title="${backup.filename}">
                        <span class="truncate">${backup.filename}</span>
                        <span class="flex-shrink-0 flex">${encryptionIcon}${cloudIcon}${lockIcon}</span>
                    </div>
                </td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('backupsTable', 6) ? '' : 'col-hidden'}">${backup.size_mb}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('backupsTable', 7) ? '' : 'col-hidden'}">${backup.duration || '...'}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${window.isColVisible('backupsTable', 8) ? '' : 'col-hidden'}">${logLink}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${window.isColVisible('backupsTable', 9) ? '' : 'col-hidden'}">${actions}</td>
            `;
            tbody.appendChild(row);
        });
    };

    // ============================================================================
    // LAZY LOADING DOS RESTORES VIA API
    // ============================================================================
    const restoreTabBtn = document.getElementById('nav-restore');
    let isFetchingRestores = false;

    window.loadRestoresLazy = async function(page = 1, append = false) {
        if (isFetchingRestores) return;
        isFetchingRestores = true;
        
        if (restoresTableBody) {
            if (!append) {
                if (!window.restoresData || window.restoresData.length === 0) {
                    restoresTableBody.innerHTML = `<tr><td colspan="8" class="text-center py-10 text-slate-400"><svg class="animate-spin h-8 w-8 text-blue-500 mx-auto mb-3" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg><p class="font-bold text-blue-500">Carregando restores da API (Lazy Load)...</p></td></tr>`;
                }
            } else {
                const tr = document.createElement('tr');
                tr.id = "loading-more-restores";
                tr.innerHTML = '<td colspan="8" class="text-center py-4 text-slate-400"><svg class="animate-spin h-5 w-5 text-blue-500 mx-auto" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg></td>';
                restoresTableBody.appendChild(tr);
            }
        }

        try {
            const safePage = encodeURIComponent(parseInt(page, 10) || 1);
            const response = await fetch(`/restores/api/data/restores?page=${safePage}&per_page=50`);
            const contentType = response.headers.get("content-type");
            if (!contentType || !contentType.includes("application/json")) {
                throw new Error("Sessão expirada ou rota de restores inoperante (Erro 404/500).");
            }
            const data = await response.json();
            
            if (!append) window.restoresData = data.restores;
            else window.restoresData = window.restoresData.concat(data.restores);
            
            if(window.renderRestoresTable) window.renderRestoresTable();

            if (data.current_page < data.total_pages && restoresTableBody) {
                const tr = document.createElement('tr');
                tr.id = "load-more-restores-row";
                const rem = data.total_items - window.restoresData.length;
                tr.innerHTML = `<td colspan="8" class="text-center py-4 border-t border-slate-700/50"><button type="button" class="px-6 py-2.5 bg-slate-800 hover:bg-slate-700 text-blue-400 rounded-lg border border-slate-600 text-sm font-bold shadow-lg" onclick="window.loadRestoresLazy(${data.current_page + 1}, true)">Carregar Mais Restores (${rem} restantes)</button></td>`;
                restoresTableBody.appendChild(tr);
            }
        } catch (error) {
            if (!append && restoresTableBody) restoresTableBody.innerHTML = '<tr><td colspan="8" class="text-center py-4 text-red-400">Erro ao carregar dados.</td></tr>';
        } finally {
            isFetchingRestores = false;
            const loader = document.getElementById('loading-more-restores');
            if (loader) loader.remove();
        }
    };

    let hasFetchedRestores = false;
    if (restoreTabBtn) {
        restoreTabBtn.addEventListener('click', () => {
            window.loadRestoresLazy(1, false);
        });
    }

    window.renderRestoresTable = function () {
        if (!restoresTableBody) return;
        restoresTableBody.innerHTML = '';
        if (window.restoresData.length === 0) {
            restoresTableBody.innerHTML = `<tr><td colspan="8" class="text-center py-4 text-slate-500">Nenhum restore encontrado.</td></tr>`;
            return;
        }

        const table = document.getElementById('restoresTable');
        if (table) {
            const ths = table.querySelectorAll('thead th');
            ths.forEach((th, idx) => {
                if (window.isColVisible('restoresTable', idx)) th.classList.remove('col-hidden');
                else th.classList.add('col-hidden');
            });
        }

        window.restoresData.forEach(restore => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';

            let statusBadge = '';
            if (restore.status === 'Success') statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-900/50 text-cyan-400 border border-emerald-700/50">Success</span>`;
            else if (restore.status === 'Failed') statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50">Failed</span>`;
            else statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">${restore.status}</span>`;

            const logLink = `<a href="/restores/restore_details/${restore.id}" class="text-blue-400 hover:text-blue-300 hover:underline">Ver Detalhes</a>`;

            let actions = '';
            if (['Success', 'Failed'].includes(restore.status)) {
                actions = `<button data-task-type="restore" data-task-id="${restore.id}" class="text-xs text-cyan-400 hover:underline analyze-ai-btn">Analisar</button>`;
                if (restore.status === 'Failed') actions += `<button data-task-type="restore" data-task-id="${restore.id}" class="ml-2 text-xs text-blue-400 hover:underline retry-restore-btn">Retentar</button>`;
            }

            const srvHost = restore.server_host || (window.serversData && window.serversData[restore.server_id] ? window.serversData[restore.server_id].host : '');
            const srvDisplay = `
                <div class="font-medium text-slate-200 truncate max-w-[150px]">${restore.server_name}</div>
                ${srvHost ? `<div class="text-[11px] text-slate-400 font-mono truncate max-w-[150px] flex items-center gap-1"><span class="w-1.5 h-1.5 rounded-full bg-cyan-400 inline-block flex-shrink-0"></span><span>${srvHost}</span></div>` : ''}
            `;

            row.innerHTML = `
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('restoresTable', 0) ? '' : 'col-hidden'}">${restore.created_at}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${window.isColVisible('restoresTable', 1) ? '' : 'col-hidden'}">${statusBadge}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('restoresTable', 2) ? '' : 'col-hidden'}" title="${restore.server_name}${srvHost ? ' (' + srvHost + ')' : ''}">${srvDisplay}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('restoresTable', 3) ? '' : 'col-hidden'}">${restore.new_db_name}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-400 ${window.isColVisible('restoresTable', 4) ? '' : 'col-hidden'}" title="${restore.backup_filename}"><div class="truncate max-w-[150px]">${restore.backup_filename}</div></td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 ${window.isColVisible('restoresTable', 5) ? '' : 'col-hidden'}">${restore.duration || '...'}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${window.isColVisible('restoresTable', 6) ? '' : 'col-hidden'}">${logLink}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm ${window.isColVisible('restoresTable', 7) ? '' : 'col-hidden'}">${actions}</td>
            `;
            restoresTableBody.appendChild(row);
        });
    };

    // Delegação de eventos robusta associada ao document para garantir funcionamento das ações
    // mesmo se a tabela de backups for reconstruída dinamicamente.
    document.addEventListener('click', async function (e) {
        // Apenas processa cliques nos botões de ação de backup dentro da tabela backupsTable
        if (!e.target.closest('#backupsTable')) return;

        // Tenta capturar o botão ou o elemento pai mais próximo que seja o botão de análise
        const analyzeBtn = e.target.closest('.analyze-ai-btn');
            if (analyzeBtn) {
                e.preventDefault();
                const { taskType, taskId } = analyzeBtn.dataset;
                if (typeof window.analyzeTaskLog === 'function') {
                    window.analyzeTaskLog(taskType, taskId);
                }
            } else if (e.target.classList.contains('mark-success-backup-btn')) {
                e.preventDefault();
                const backupId = e.target.dataset.backupId;
                if (!confirm('Deseja alterar o status deste backup para Success?')) return;
                try {
                    const response = await fetch(`/api/backup/${encodeURIComponent(backupId)}/change_status`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ status: 'Success' })
                    });
                    const result = await response.json();
                    if (result.status === 'success') {
                        if (typeof window.showToast === 'function') window.showToast(result.message, 'success');
                        window.loadBackupsLazy(1, false);
                    } else {
                        if (typeof window.showToast === 'function') window.showToast(result.message, 'error');
                    }
                } catch (err) {
                    if (typeof window.showToast === 'function') window.showToast(`Erro: ${err.message}`, 'error');
                }
            } else if (e.target.classList.contains('retry-backup-btn')) {
                e.preventDefault();
                const backupId = e.target.dataset.taskId;
                try {
                    const url = window.BACKUPS_RETRY_URL_TEMPLATE
                        ? window.BACKUPS_RETRY_URL_TEMPLATE.replace('BACKUP_ID', encodeURIComponent(backupId))
                        : `/retry_backup/${encodeURIComponent(backupId)}`;
                    const response = await fetch(url, { method: 'POST' });
                    const result = await response.json();
                    if (!response.ok) throw new Error(result.message || 'Erro no servidor.');
                    if (typeof window.showToast === 'function') window.showToast(result.message, 'success');
                    const newBackupEntry = { ...result.backup_details, status: 'Pending' };
                    window.backupsData.unshift(newBackupEntry);
                    window.renderBackupsTable();
                    if (typeof window.monitorBackupProgress === 'function') window.monitorBackupProgress(result.backup_details.task_id);
                } catch (error) {
                    if (typeof window.showToast === 'function') window.showToast(`Erro ao retentar backup: ${error.message}`, 'error');
                }
            } else if (e.target.classList.contains('pause-backup-btn')) {
                e.preventDefault();
                const backupId = e.target.dataset.backupId;
                try {
                    const response = await fetch(`/pause_backup/${encodeURIComponent(backupId)}`, { method: 'POST' });
                    const result = await response.json();
                    if (result.status === 'success') {
                        if (typeof window.showToast === 'function') window.showToast(result.message, 'success');
                    } else {
                        if (typeof window.showToast === 'function') window.showToast(result.message, 'error');
                    }
                } catch (err) { if (typeof window.showToast === 'function') window.showToast(`Erro: ${err.message}`, 'error'); }
            } else if (e.target.classList.contains('resume-backup-btn')) {
                e.preventDefault();
                const backupId = e.target.dataset.backupId;
                try {
                    const response = await fetch(`/resume_backup/${encodeURIComponent(backupId)}`, { method: 'POST' });
                    const result = await response.json();
                    if (result.status === 'success') {
                        if (typeof window.showToast === 'function') window.showToast(result.message, 'success');
                    } else {
                        if (typeof window.showToast === 'function') window.showToast(result.message, 'error');
                    }
                } catch (err) { if (typeof window.showToast === 'function') window.showToast(`Erro: ${err.message}`, 'error'); }
            } else if (e.target.classList.contains('view-upload-btn')) {
                e.preventDefault();
                const backupId = e.target.dataset.backupId;
                if (typeof window.openUploadProgressModal === 'function') window.openUploadProgressModal(backupId);
            } else if (e.target.classList.contains('delete-backup-btn')) {
                e.preventDefault();
                const backupId = e.target.dataset.backupId;
                if (!confirm('Tem certeza que deseja excluir este backup permanentemente? Isso removerá os arquivos locais e da nuvem (se houver).')) return;
                try {
                    const url = window.BACKUPS_DELETE_URL_TEMPLATE
                        ? window.BACKUPS_DELETE_URL_TEMPLATE.replace('BACKUP_ID', encodeURIComponent(backupId))
                        : `/delete_backup/${encodeURIComponent(backupId)}`;
                    const response = await fetch(url, { method: 'POST' });
                    const result = await response.json();
                    if (!response.ok) throw new Error(result.message || 'Erro no servidor.');
                    if (typeof window.showToast === 'function') window.showToast(result.message, 'success');
                    e.target.closest('tr').remove();
                    window.backupsData = window.backupsData.filter(b => b.id != backupId);
                } catch (error) {
                    if (typeof window.showToast === 'function') window.showToast(`Erro ao excluir backup: ${error.message}`, 'error');
                }
            } else if (e.target.classList.contains('cancel-backup-btn')) {
                e.preventDefault();
                const backupId = e.target.dataset.backupId;
                if (!confirm('Deseja realmente cancelar este backup?')) return;
                try {
                    const url = window.BACKUPS_CANCEL_URL_TEMPLATE
                        ? window.BACKUPS_CANCEL_URL_TEMPLATE.replace('BACKUP_ID', encodeURIComponent(backupId))
                        : `/cancel_backup/${encodeURIComponent(backupId)}`;
                    const response = await fetch(url, { method: 'POST' });
                    const result = await response.json();
                    if (!response.ok) throw new Error(result.message || 'Erro no servidor.');
                    if (typeof window.showToast === 'function') window.showToast(result.message, 'success');
                    
                    const backupObj = window.backupsData.find(b => b.id == backupId);
                    if (backupObj) {
                        backupObj.status = 'Failed';
                        backupObj.error_details = 'Cancelado manualmente pelo usuário.';
                    }
                    window.renderBackupsTable();
                } catch (error) {
                    if (typeof window.showToast === 'function') window.showToast(`Erro ao cancelar backup: ${error.message}`, 'error');
                }
            } else if (e.target.classList.contains('download-backup-btn')) {
                e.preventDefault();
                const btn = e.target;
                const backupId = btn.dataset.backupId;
                const isLocal = btn.dataset.isLocal === 'true';
                const hasCloud = btn.dataset.hasCloud === 'true';
                if (!isLocal && hasCloud) {
                    if (confirm('O arquivo de backup não foi encontrado localmente. Deseja baixá-lo do armazenamento em nuvem? Isso pode levar algum tempo.')) {
                        window.location.href = `/decrypt_download/${backupId}`;
                    }
                } else if (!isLocal && !hasCloud) {
                    if (typeof window.showToast === 'function') window.showToast('Arquivo não encontrado localmente e sem backup na nuvem.', 'error');
                } else {
                    window.location.href = `/decrypt_download/${backupId}`;
                }
            } else if (e.target.classList.contains('create-explorer-btn')) {
                e.preventDefault();
                const btn = e.target;
                const backupId = btn.dataset.backupId;
                const originalText = btn.textContent;
                btn.disabled = true;
                btn.textContent = 'Montando...';
                
                try {
                    const response = await fetch('/explorer/api/start', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ backup_id: backupId })
                    });
                    const result = await response.json();
                    if (!response.ok) throw new Error(result.message || 'Erro ao iniciar exploração.');
                    
                    if (window.showToast) window.showToast(result.message, 'success');
                    
                    if (result.explorer_details && window.activeExplorersData) {
                        window.activeExplorersData.unshift(result.explorer_details);
                        if (window.renderActiveExplorersTable) window.renderActiveExplorersTable();
                        if (window.monitorBackupProgress) window.monitorBackupProgress(result.explorer_details.task_id);
                        
                        // Reseta o botão
                        btn.disabled = false;
                        btn.textContent = originalText;
                    } else {
                        setTimeout(() => location.reload(), 1500);
                    }
                } catch (error) {
                    if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
                    btn.disabled = false;
                    btn.textContent = originalText;
                }
            }
        });

    if (restoresTableBody) {
        restoresTableBody.addEventListener('click', async function (e) {
            const analyzeBtn = e.target.closest('.analyze-ai-btn');
            if (analyzeBtn) {
                e.preventDefault();
                const { taskType, taskId } = analyzeBtn.dataset;
                if (window.analyzeTaskLog) {
                    window.analyzeTaskLog(taskType, taskId);
                }
            } else if (e.target.classList.contains('retry-restore-btn')) {
                e.preventDefault();
                const restoreId = e.target.dataset.taskId;
                try {
                    const url = window.RESTORES_RETRY_URL_TEMPLATE
                        ? window.RESTORES_RETRY_URL_TEMPLATE.replace('RESTORE_ID', encodeURIComponent(restoreId))
                        : `/restores/retry_restore/${encodeURIComponent(restoreId)}`;
                    const response = await fetch(url, { method: 'POST' });
                    const result = await response.json();
                    if (!response.ok) throw new Error(result.message || 'Erro no servidor.');
                    if (typeof window.showToast === 'function') window.showToast(result.message, 'success');
                    const newRestoreEntry = { ...result.restore_details, status: 'Pending' };
                    window.restoresData.unshift(newRestoreEntry);
                    window.renderRestoresTable();
                    if (typeof window.monitorBackupProgress === 'function') window.monitorBackupProgress(result.restore_details.task_id);
                } catch (error) {
                    if (typeof window.showToast === 'function') window.showToast(`Erro ao retentar restore: ${error.message}`, 'error');
                }
            }
        });
    }

    // Removida chamada automática, agora será populada pela API no clique

    // --- Lógica da Aba de Restore ---
    const restoreForm = document.getElementById('restoreForm');
    if (restoreForm) {
        const serverDestinoSelect = document.getElementById('restore_server_destino');
        const backupBrowser = document.getElementById('backup-browser');
        const selectedBackupPathEl = document.getElementById('selected-backup-path');
        const hiddenBackupPathInput = document.getElementById('hidden_backup_path');
        const hiddenResticSnapshotInput = document.getElementById('hidden_restic_snapshot_id');
        const startRestoreBtn = document.getElementById('startRestoreBtn');
        const setNowBtn = document.getElementById('setNowBtn');
        const clientTimezoneOffsetInput = document.getElementById('client_timezone_offset');
        const restoreLinkedWalDiv = document.getElementById('restore_linked_wal_div');
        const restorePitrTimeDiv = document.getElementById('restore_pitr_time_div');
        const restorePitrActionDiv = document.getElementById('restore_pitr_action_div');
        
        // Show/hide PITR options based on db_type
        if (serverDestinoSelect) {
            serverDestinoSelect.addEventListener('change', () => {
                const srv = window.serversData[serverDestinoSelect.value];
                const isPostgres = srv && srv.db_type === 'postgres';
                if (restorePitrTimeDiv) restorePitrTimeDiv.classList.toggle('hidden', !isPostgres);
                if (restorePitrActionDiv) restorePitrActionDiv.classList.toggle('hidden', !isPostgres);
                if (restoreLinkedWalDiv) restoreLinkedWalDiv.classList.toggle('hidden', !isPostgres);
            });
        }

        // File Browser
        const tabSourceFile = document.getElementById('tab-source-file');
        const tabSourceRestic = document.getElementById('tab-source-restic');
        const backupBrowserContainer = document.getElementById('backup-browser-container');
        const resticBrowserContainer = document.getElementById('restic-browser-container');
        const resticSnapshotsList = document.getElementById('restic-snapshots-list');
        const selectedResticSnapshotEl = document.getElementById('selected-restic-snapshot');

        // SQL Server specific
        const overwriteDbSelect = document.getElementById('restore_overwrite_db');
        const sqlFileMappingDiv = document.getElementById('sql_file_mapping_div');
        const sqlFilesTableBody = document.querySelector('#sql_files_table tbody');
        const loadSqlFilesBtn = document.getElementById('load_sql_files_btn');
        const moveFilesJsonInput = document.getElementById('move_files_json');

        // --- Tab Switching ---
        if (tabSourceFile && tabSourceRestic) {
            tabSourceFile.addEventListener('click', () => {
                backupBrowserContainer.classList.remove('hidden');
                resticBrowserContainer.classList.add('hidden');
                tabSourceFile.classList.add('text-cyan-400', 'border-emerald-400');
                tabSourceFile.classList.remove('text-slate-400');
                tabSourceRestic.classList.add('text-slate-400');
                tabSourceRestic.classList.remove('text-cyan-400', 'border-emerald-400');
                hiddenResticSnapshotInput.value = '';
                selectedResticSnapshotEl.textContent = 'Nenhum snapshot selecionado';
            });
            tabSourceRestic.addEventListener('click', () => {
                backupBrowserContainer.classList.add('hidden');
                resticBrowserContainer.classList.remove('hidden');
                tabSourceRestic.classList.add('text-cyan-400', 'border-emerald-400');
                tabSourceRestic.classList.remove('text-slate-400');
                tabSourceFile.classList.add('text-slate-400');
                tabSourceFile.classList.remove('text-cyan-400', 'border-emerald-400');
                hiddenBackupPathInput.value = '';
                selectedBackupPathEl.textContent = 'Nenhum arquivo selecionado';
                loadResticSnapshots();
            });
        }

        // --- File Browser Logic ---
        let currentBackupBrowserPath = '';
        const toggleHideLogs = document.getElementById('toggle-hide-logs');
        if (toggleHideLogs && !toggleHideLogs.dataset.bound) {
            toggleHideLogs.dataset.bound = 'true';
            toggleHideLogs.addEventListener('change', () => {
                loadBackupBrowser(currentBackupBrowserPath);
            });
        }

        async function loadBackupBrowser(path = '') {
            if (!backupBrowser) return;
            currentBackupBrowserPath = path;
            const serverId = serverDestinoSelect.value;
            const dbType = serverId && window.serversData[serverId] ? window.serversData[serverId].db_type : '';
            const hideLogs = toggleHideLogs ? toggleHideLogs.checked : true;

            backupBrowser.innerHTML = '<p class="text-slate-400 animate-pulse">Carregando...</p>';
            try {
                const response = await fetch(`/api/browse_backups?path=${encodeURIComponent(path)}&db_type=${encodeURIComponent(dbType)}&include_logs=${!hideLogs}`);
                const contentType = response.headers.get("content-type");
                if (!contentType || !contentType.includes("application/json")) {
                    throw new Error("Sessão expirada ou rota do File Explorer inoperante (Erro 404/500).");
                }
                const data = await response.json();
                if (data.error) throw new Error(data.error);

                backupBrowser.innerHTML = '';

                // "Go Up" link
                if (data.current_path) {
                    const parentPath = data.current_path.substring(0, data.current_path.lastIndexOf('/'));
                    const upLink = document.createElement('a');
                    upLink.href = '#';
                    upLink.className = 'block text-cyan-400 hover:underline';
                    upLink.textContent = '.. (Voltar)';
                    upLink.onclick = (e) => { e.preventDefault(); loadBackupBrowser(parentPath); };
                    backupBrowser.appendChild(upLink);
                }

                data.items.forEach(item => {
                    const itemEl = document.createElement('a');
                    itemEl.href = '#';
                    itemEl.className = 'block hover:bg-slate-800/60 p-1 rounded';
                    itemEl.onclick = (e) => {
                        e.preventDefault();
                        if (item.type === 'directory') {
                            loadBackupBrowser(item.path);
                        } else {
                            selectedBackupPathEl.textContent = item.path;
                            hiddenBackupPathInput.value = item.path;
                            if (dbType === 'sqlserver' && loadSqlFilesBtn) {
                                loadSqlFilesBtn.click();
                            }
                        }
                    };
                    itemEl.innerHTML = `
                        <span class="${item.type === 'directory' ? 'text-blue-400' : 'text-slate-300'}">
                            ${item.type === 'directory' ? '📁' : '📄'} ${item.name}
                        </span>
                    `;
                    backupBrowser.appendChild(itemEl);
                });
            } catch (error) {
                backupBrowser.innerHTML = `<p class="text-red-400">Erro: ${error.message}</p>`;
            }
        }

        // --- Restic Browser Logic ---
        async function loadResticSnapshots() {
            if (!resticSnapshotsList) return;
            resticSnapshotsList.innerHTML = '<p class="text-slate-400 animate-pulse">Carregando snapshots...</p>';
            try {
                const response = await fetch('/api/restic/snapshots');
                const data = await response.json();
                if (data.status !== 'success') throw new Error(data.message);

                resticSnapshotsList.innerHTML = '';
                if (data.snapshots.length === 0) {
                    resticSnapshotsList.innerHTML = '<p class="text-slate-500">Nenhum snapshot encontrado.</p>';
                    return;
                }
                data.snapshots.forEach(snap => {
                    const itemEl = document.createElement('a');
                    itemEl.href = '#';
                    itemEl.className = 'block hover:bg-slate-800/60 p-2 rounded border border-transparent hover:border-emerald-500';
                    itemEl.onclick = (e) => {
                        e.preventDefault();
                        selectedResticSnapshotEl.textContent = `ID: ${snap.short_id} | Tags: ${snap.tags.join(', ')}`;
                        hiddenResticSnapshotInput.value = snap.id;
                        // Remove a seleção de arquivo para não enviar ambos
                        hiddenBackupPathInput.value = '';
                        selectedBackupPathEl.textContent = 'Nenhum arquivo selecionado';
                    };

                    const sizeMb = snap.size_bytes ? (snap.size_bytes / (1024 * 1024)).toFixed(2) : 'N/A';
                    const date = new Date(snap.time).toLocaleString();

                    itemEl.innerHTML = `
                        <div class="flex justify-between items-center">
                            <span class="text-emerald-400 font-bold">${snap.short_id}</span>
                            <span class="text-xs text-slate-400">${date}</span>
                        </div>
                        <div class="text-xs text-slate-300 mt-1">
                            Tags: <span class="font-mono">${snap.tags.join(', ')}</span> | Tamanho: ${sizeMb} MB
                        </div>
                    `;
                    resticSnapshotsList.appendChild(itemEl);
                });
            } catch (error) {
                resticSnapshotsList.innerHTML = `<p class="text-red-400">Erro: ${error.message}</p>`;
            }
        }

        // --- Form Logic ---
        if (serverDestinoSelect) {
            serverDestinoSelect.addEventListener('change', () => {
                loadBackupBrowser();
                if (window.updateUIForServerType) window.updateUIForServerType(serverDestinoSelect.value, 'restore');
                if (window.updateMaskingAvailability) window.updateMaskingAvailability('restore_server_destino', 'restore_masking_enabled');

                // Populate overwrite DB select for SQL Server
                const serverId = serverDestinoSelect.value;
                const server = window.serversData[serverId];
                if (server && server.db_type === 'sqlserver' && overwriteDbSelect) {
                    overwriteDbSelect.disabled = true;
                    overwriteDbSelect.innerHTML = '<option value="">Carregando...</option>';
                fetch(`/api/databases/${encodeURIComponent(serverId)}`)
                        .then(res => res.json())
                        .then(dbs => {
                            overwriteDbSelect.innerHTML = '<option value="">-- Sobrescrever Banco Existente --</option>';
                            if (!dbs.error) {
                                dbs.forEach(db => overwriteDbSelect.add(new Option(db, db)));
                                overwriteDbSelect.disabled = false;
                            }
                        });
                }
            });
        }

        if (overwriteDbSelect) {
            overwriteDbSelect.addEventListener('change', function () {
                if (this.value) {
                    const newDbNameInput = restoreForm.querySelector('input[name="new_db_name"]');
                    if (newDbNameInput) newDbNameInput.value = this.value;
                    if (loadSqlFilesBtn) loadSqlFilesBtn.click();
                }
            });
        }

        if (loadSqlFilesBtn) {
            loadSqlFilesBtn.addEventListener('click', async () => {
                const serverId = serverDestinoSelect.value;
                const backupPath = hiddenBackupPathInput.value;
                if (!serverId || !backupPath) {
                    if (window.showToast) window.showToast('Selecione o servidor de destino e o arquivo de backup.', 'error');
                    return;
                }

                sqlFilesTableBody.innerHTML = '<tr><td colspan="2" class="text-center text-slate-400 animate-pulse">Lendo arquivo...</td></tr>';
                sqlFileMappingDiv.classList.remove('hidden');

                // Garante que o input de sufixo exista visualmente
                let suffixContainer = document.getElementById('suffix_container');
                if (!suffixContainer) {
                    suffixContainer = document.createElement('div');
                    suffixContainer.id = 'suffix_container';
                    suffixContainer.className = 'mb-3 flex items-center space-x-2 bg-slate-800/40 p-2 rounded border border-slate-700/50';
                    suffixContainer.innerHTML = `
                        <label class="text-xs text-slate-400">Sufixo para os arquivos físicos:</label>
                        <input type="text" id="restore_file_suffix" class="bg-slate-900 border border-slate-600 rounded px-2 py-1 text-xs text-cyan-400 focus:ring-blue-500 focus:border-blue-500" placeholder="Ex: _teste">
                        <button type="button" id="apply_suffix_btn" class="px-3 py-1 bg-blue-600 hover:bg-blue-500 text-white rounded text-xs font-bold transition-colors">Aplicar Sufixo</button>
                    `;
                    sqlFileMappingDiv.insertBefore(suffixContainer, sqlFileMappingDiv.firstChild);

                    document.getElementById('apply_suffix_btn').addEventListener('click', () => {
                        if (loadSqlFilesBtn) loadSqlFilesBtn.click();
                    });
                }

                try {
                    const newDbName = restoreForm.querySelector('input[name="new_db_name"]').value;
                    const fileSuffixInput = document.getElementById('restore_file_suffix');
                    const fileSuffix = fileSuffixInput ? fileSuffixInput.value.trim() : '';

                    const response = await fetch('/api/sqlserver/get_backup_filelist', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ 
                            server_id: serverId, 
                            backup_path: backupPath,
                            new_db_name: newDbName, // Envia o novo nome para o backend sugerir caminhos
                            file_suffix: fileSuffix
                        })
                    });
                    
                    const contentType = response.headers.get("content-type");
                    if (!contentType || !contentType.includes("application/json")) {
                        const text = await response.text();
                        if (text.toLowerCase().includes("login") && text.toLowerCase().includes("<!doctype html>")) {
                            throw new Error("Sessão expirada. Recarregue a página e faça login novamente.");
                        }
                        console.error("Erro HTML:", text);
                        throw new Error("O servidor retornou uma página de erro (HTML). Verifique os logs (pode ser timeout ou erro 500).");
                    }
                    
                    const data = await response.json();
                    if (data.status !== 'success') throw new Error(data.message);

                    sqlFilesTableBody.innerHTML = '';
                    data.files.forEach(file => {
                        const row = document.createElement('tr');
                        row.innerHTML = `
                            <td class="py-1 pr-2 text-slate-400">${file.logical_name}</td>
                            <td class="py-1"><input type="text" data-logical-name="${file.logical_name}" class="sql-physical-path w-full bg-slate-800/60 border border-slate-600 rounded px-2 py-1 text-xs text-cyan-400" value="${file.suggested_physical_name || file.physical_name}"></td>
                        `;
                        sqlFilesTableBody.appendChild(row);
                    });
                } catch (error) {
                    sqlFilesTableBody.innerHTML = `<tr><td colspan="2" class="text-center text-red-400">${error.message}</td></tr>`;
                }
            });
        }

        // --- Schemas Selection in Restore ---
        const restoreSchemasOnly = document.getElementById('restore_schemas_only');
        const restoreSchemasContainer = document.getElementById('restore_schemas_container');
        const restoreSchemasSelect = document.getElementById('restore_schemas_select');
        const restoreSchemasText = document.getElementById('restore_schemas_text');
        const btnRefreshRestoreSchemas = document.getElementById('btn_refresh_restore_schemas');

        if (restoreSchemasOnly && restoreSchemasContainer) {
            restoreSchemasOnly.addEventListener('change', () => {
                restoreSchemasContainer.classList.toggle('hidden', !restoreSchemasOnly.checked);
                if (restoreSchemasOnly.checked && restoreSchemasSelect && restoreSchemasSelect.options.length <= 1) {
                    loadRestoreSchemas();
                }
            });
        }

        if (restoreSchemasSelect && restoreSchemasText) {
            restoreSchemasSelect.addEventListener('change', () => {
                const selected = Array.from(restoreSchemasSelect.selectedOptions).map(opt => opt.value);
                restoreSchemasText.value = selected.join(', ');
            });
        }

        if (btnRefreshRestoreSchemas) {
            btnRefreshRestoreSchemas.addEventListener('click', (e) => {
                e.preventDefault();
                loadRestoreSchemas();
            });
        }

        async function loadRestoreSchemas() {
            if (!restoreSchemasSelect) return;
            const serverId = serverDestinoSelect ? serverDestinoSelect.value : '';
            const newDbNameInput = restoreForm.querySelector('input[name="new_db_name"]');
            const newDbName = newDbNameInput ? newDbNameInput.value.trim() : '';

            restoreSchemasSelect.innerHTML = '<option disabled selected>Carregando schemas...</option>';
            try {
                let targetServerId = serverId;
                let targetDb = newDbName || 'postgres';

                if (!targetServerId) {
                    restoreSchemasSelect.innerHTML = '<option disabled selected>Selecione um servidor de destino acima</option>';
                    return;
                }

                const response = await fetch(`/api/schemas/${encodeURIComponent(targetServerId)}/${encodeURIComponent(targetDb)}`);
                const schemas = await response.json();
                if (schemas.error) throw new Error(schemas.error);

                restoreSchemasSelect.innerHTML = '';
                if (!Array.isArray(schemas) || schemas.length === 0) {
                    restoreSchemasSelect.innerHTML = '<option disabled selected>Nenhum schema adicional encontrado</option>';
                    return;
                }

                schemas.forEach(schema => {
                    const opt = document.createElement('option');
                    opt.value = schema;
                    opt.textContent = schema;
                    restoreSchemasSelect.appendChild(opt);
                });
            } catch (err) {
                restoreSchemasSelect.innerHTML = '<option disabled selected>Digite os schemas manualmente no campo abaixo</option>';
            }
        }

        let currentMaxSafeIso = null;

        window.loadPitrTimeline = async function() {
            const backupPath = document.getElementById('hidden_backup_path')?.value || '';
            const serverId = document.getElementById('restore_server_destino')?.value || '';
            const timelineCard = document.getElementById('pitr_timeline_card');
            if (!timelineCard) return;

            if (!backupPath && !serverId) {
                timelineCard.classList.add('hidden');
                return;
            }

            try {
                const params = new URLSearchParams();
                if (backupPath) params.append('backup_path', backupPath);
                if (serverId) params.append('server_id', serverId);

                const resp = await fetch(`/restores/api/pitr_timeline?${params.toString()}`);
                const data = await resp.json();

                if (data.status === 'success' && data.has_base) {
                    timelineCard.classList.remove('hidden');
                    document.getElementById('pitr_base_time').textContent = data.base_time || '-';
                    document.getElementById('pitr_max_safe_time').textContent = data.max_safe_time || '-';
                    document.getElementById('pitr_wal_count_badge').textContent = `${data.wal_count} WALs disponíveis`;
                    currentMaxSafeIso = data.max_safe_iso;

                    const selectDiv = document.getElementById('pitr_wal_select_div');
                    const selectEl = document.getElementById('pitr_wal_select');

                    if (data.wal_list && data.wal_list.length > 0) {
                        selectDiv.classList.remove('hidden');
                        selectEl.innerHTML = '<option value="">-- Selecione um ponto específico --</option>';
                        data.wal_list.forEach(w => {
                            const opt = document.createElement('option');
                            opt.value = w.iso_time;
                            opt.textContent = `${w.created_at} (${w.size_mb}) - ${w.filename}`;
                            selectEl.appendChild(opt);
                        });
                    } else {
                        selectDiv.classList.add('hidden');
                    }
                } else {
                    timelineCard.classList.add('hidden');
                }
            } catch (err) {
                console.error('Erro ao carregar linha do tempo de PITR:', err);
            }
        };

        const setLatestWalBtn = document.getElementById('setLatestWalBtn');
        if (setLatestWalBtn) {
            setLatestWalBtn.addEventListener('click', () => {
                if (currentMaxSafeIso) {
                    document.getElementById('restore_target_time').value = currentMaxSafeIso.slice(0, 19);
                } else {
                    window.loadPitrTimeline().then(() => {
                        if (currentMaxSafeIso) {
                            document.getElementById('restore_target_time').value = currentMaxSafeIso.slice(0, 19);
                        }
                    });
                }
            });
        }

        const pitrWalSelect = document.getElementById('pitr_wal_select');
        if (pitrWalSelect) {
            pitrWalSelect.addEventListener('change', (e) => {
                if (e.target.value) {
                    document.getElementById('restore_target_time').value = e.target.value.slice(0, 19);
                }
            });
        }

        const restoreServerSelect = document.getElementById('restore_server_destino');
        if (restoreServerSelect) {
            restoreServerSelect.addEventListener('change', () => {
                if (window.loadPitrTimeline) window.loadPitrTimeline();
            });
        }

        if (setNowBtn) {
            setNowBtn.addEventListener('click', () => {
                const now = new Date();
                now.setMinutes(now.getMinutes() - now.getTimezoneOffset());
                document.getElementById('restore_target_time').value = now.toISOString().slice(0, 16);
            });
        }

        restoreForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            startRestoreBtn.disabled = true;
            startRestoreBtn.textContent = 'Iniciando...';

            // Set timezone offset
            if (clientTimezoneOffsetInput) {
                clientTimezoneOffsetInput.value = new Date().getTimezoneOffset();
            }

            // Collect SQL file mapping
            const moveFiles = [];
            if (sqlFileMappingDiv && !sqlFileMappingDiv.classList.contains('hidden')) {
                sqlFilesTableBody.querySelectorAll('input.sql-physical-path').forEach(input => {
                    moveFiles.push({
                        logical_name: input.dataset.logicalName,
                        physical_name: input.value
                    });
                });
                moveFilesJsonInput.value = JSON.stringify(moveFiles);
            }

            const formData = new FormData(restoreForm);
            try {
                const response = await fetch('/restores/start_restore', { method: 'POST', body: formData });
                
                const contentType = response.headers.get("content-type");
                if (!contentType || !contentType.includes("application/json")) {
                    const text = await response.text();
                    if (text.toLowerCase().includes("login") && text.toLowerCase().includes("<!doctype html>")) {
                        throw new Error("Sessão expirada. Recarregue a página e faça login novamente.");
                    }
                    console.error("Erro HTML:", text);
                    throw new Error("O servidor retornou um erro interno (HTML). Verifique os logs do servidor.");
                }
                
                const result = await response.json();
                if (!response.ok) throw new Error(result.message || 'Erro no servidor.');

                if (window.showToast) window.showToast(result.message, 'success');

                const newRestoreEntry = { ...result.restore_details, status: 'Pending' };
                window.restoresData.unshift(newRestoreEntry);
                window.renderRestoresTable();

                if (window.monitorBackupProgress) window.monitorBackupProgress(result.restore_details.task_id);

                restoreForm.reset();
                selectedBackupPathEl.textContent = 'Nenhum arquivo selecionado';
                selectedResticSnapshotEl.textContent = 'Nenhum snapshot selecionado';
                sqlFileMappingDiv.classList.add('hidden');
                sqlFilesTableBody.innerHTML = '';

            } catch (error) {
                if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
            } finally {
                startRestoreBtn.disabled = false;
                startRestoreBtn.textContent = 'Iniciar Restore';
            }
        });

        // Initial load
        loadBackupBrowser();
    }

    // Dispara o fetch se o usuário clicar na aba
    window.triggerLazyLoad = function() {
        window.loadBackupsLazy(1, false);
    };

    if (backupsTabBtn) backupsTabBtn.addEventListener('click', window.triggerLazyLoad);
    if (explorerTabBtn) explorerTabBtn.addEventListener('click', window.triggerLazyLoad);
    
    // Tratamento para caso as abas já estejam ativas no F5
    setTimeout(() => {
        const backupsContent = document.getElementById('backupsTab');
        const explorerContent = document.getElementById('explorerTab');
        const restoreContent = document.getElementById('restoreTab');
        const cloneContent = document.getElementById('cloneDbTab');
        const dataMigContent = document.getElementById('dataMigrationTab');

        if ((backupsContent && !backupsContent.classList.contains('hidden')) || 
            (explorerContent && !explorerContent.classList.contains('hidden'))) {
            window.triggerLazyLoad();
        }

        if (restoreContent && !restoreContent.classList.contains('hidden')) {
            window.loadRestoresLazy(1, false);
        }

        if ((cloneContent && !cloneContent.classList.contains('hidden')) || 
            (dataMigContent && !dataMigContent.classList.contains('hidden'))) {
            if (typeof window.loadMigrationsLazy === 'function') {
                window.loadMigrationsLazy(1, false);
            }
        }
    }, 300);

    // Adiciona o evento de clique na própria tabela de Explorer
    if (explorerBackupsTableBody) {
        explorerBackupsTableBody.addEventListener('click', async function (e) {
            if (e.target.classList.contains('create-explorer-btn')) {
                e.preventDefault();
                const btn = e.target;
                const originalText = btn.textContent;
                btn.disabled = true;
                btn.textContent = 'Montando...';
                try {
                    const response = await fetch('/explorer/api/start', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ backup_id: btn.dataset.backupId })
                    });
                    const result = await response.json();
                    if (!response.ok) throw new Error(result.message);
                    if (window.showToast) window.showToast(result.message, 'success');
                    
                    if (result.explorer_details && window.activeExplorersData) {
                        window.activeExplorersData.unshift(result.explorer_details);
                        if (window.renderActiveExplorersTable) window.renderActiveExplorersTable();
                        if (window.monitorBackupProgress) window.monitorBackupProgress(result.explorer_details.task_id);
                        
                        btn.disabled = false;
                        btn.textContent = originalText;
                    } else {
                        setTimeout(() => location.reload(), 1500); // Recarrega para mostrar a sessão ativa
                    }
                } catch (err) {
                    if (window.showToast) window.showToast(`Erro: ${err.message}`, 'error');
                    btn.disabled = false;
                    btn.textContent = originalText || 'Explorar Dados';
                }
            }
        });
    }
    // --- EVENT LISTENERS PARA OS FILTROS DE HISTÓRICO DE BACKUPS ---
    const backupServerFilter = document.getElementById('backup-server-filter');
    const backupModeFilter = document.getElementById('backup-mode-filter');
    const backupStatusFilter = document.getElementById('backup-status-filter');
    const backupSearchInput = document.getElementById('backup-search');

    if (backupServerFilter) {
        backupServerFilter.addEventListener('change', () => {
            window.loadBackupsLazy(1, false);
        });
    }

    if (backupModeFilter) {
        backupModeFilter.addEventListener('change', () => {
            window.loadBackupsLazy(1, false);
        });
    }

    if (backupStatusFilter) {
        backupStatusFilter.addEventListener('change', () => {
            window.loadBackupsLazy(1, false);
        });
    }

    if (backupSearchInput) {
        let searchTimeout = null;
        backupSearchInput.addEventListener('input', () => {
            clearTimeout(searchTimeout);
            searchTimeout = setTimeout(() => {
                window.loadBackupsLazy(1, false);
            }, 300);
        });
    }

    // --- AUTO-REFRESH DE TAREFAS ATIVAS ---
    // Executa a cada 4 segundos apenas se houver alguma tarefa pendente ou rodando
    setInterval(() => {
        // 1. Verifica se há backups ativos
        const hasActiveBackups = window.backupsData && window.backupsData.some(b => 
            ['Running', 'Pending', 'Backing up', 'Restoring'].includes(b.status)
        );
        if (hasActiveBackups) {
            window.loadBackupsLazy(1, false);
        }

        // 2. Verifica se há restores ativos
        const hasActiveRestores = window.restoresData && window.restoresData.some(r => 
            ['Running', 'Pending', 'Restoring'].includes(r.status)
        );
        if (hasActiveRestores) {
            window.loadRestoresLazy(1, false);
        }

        // 3. Verifica se há migrações ativas
        const hasActiveMigrations = window.migrationsData && window.migrationsData.some(m => 
            ['Running', 'Pending', 'Backing up', 'Restoring'].includes(m.status)
        );
        if (hasActiveMigrations && typeof window.loadMigrationsLazy === 'function') {
            window.loadMigrationsLazy(1, false);
        }
    }, 4000);
});