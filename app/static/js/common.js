// --- Toast Notification Logic ---
window.showToast = function (message, type = 'success') {
    const container = document.getElementById('toast-container');
    if (!container) return;

    const toast = document.createElement('div');
    const bgColor = type === 'success' ? 'bg-green-600' : 'bg-red-600';
    const icon = type === 'success'
        ? `<svg class="w-5 h-5" fill="currentColor" viewBox="0 0 20 20"><path fill-rule="evenodd" d="M10 18a8 8 0 100-16 8 8 0 000 16zm3.707-9.293a1 1 0 00-1.414-1.414L9 10.586 7.707 9.293a1 1 0 00-1.414 1.414l2 2a1 1 0 001.414 0l4-4z" clip-rule="evenodd"></path></svg>`
        : `<svg class="w-5 h-5" fill="currentColor" viewBox="0 0 20 20"><path fill-rule="evenodd" d="M10 18a8 8 0 100-16 8 8 0 000 16zM8.707 7.293a1 1 0 00-1.414 1.414L8.586 10l-1.293 1.293a1 1 0 101.414 1.414L10 11.414l1.293 1.293a1 1 0 001.414-1.414L11.414 10l1.293-1.293a1 1 0 00-1.414-1.414L10 8.586 8.707 7.293z" clip-rule="evenodd"></path></svg>`;

    toast.className = `flex items-center w-full max-w-xs p-4 text-white ${bgColor} rounded-lg shadow-lg transform transition-all duration-300 translate-x-full opacity-0`;
    toast.innerHTML = `
    <div class="inline-flex items-center justify-center flex-shrink-0 w-8 h-8 rounded-lg">${icon}</div>
    <div class="ml-3 text-sm font-normal">${message}</div>
    `;
    container.appendChild(toast);

    setTimeout(() => { toast.classList.remove('translate-x-full', 'opacity-0'); }, 100);
    setTimeout(() => {
        toast.classList.add('opacity-0');
        toast.addEventListener('transitionend', () => toast.remove());
    }, 4000);
};

// --- Helper: Badge de Modo de Backup ---
window.getModeBadge = function (mode) {
    if (mode === 'physical') {
        return '<span class="text-purple-400 text-xs border border-purple-500/30 px-1 rounded">Físico</span>';
    } else if (mode === 'full') {
        return '<span class="text-blue-400 text-xs border border-blue-500/30 px-1 rounded">FULL</span>';
    } else if (mode === 'diff') {
        return '<span class="text-yellow-400 text-xs border border-yellow-500/30 px-1 rounded">DIFF</span>';
    } else if (mode === 'log') {
        return '<span class="text-slate-400 text-xs border border-gray-500/30 px-1 rounded">LOG</span>';
    } else if (mode === 'wal') {
        return '<span class="text-emerald-400 text-xs border border-emerald-500/30 px-1 rounded">WAL</span>';
    }
    return '<span class="text-slate-500 text-xs">Lógico</span>';
};

// --- Column Manager Logic ---
window.defaultColConfig = {};

window.getColumnConfig = function (tableId) {
    const stored = localStorage.getItem(`col_config_${tableId}`);
    return stored ? JSON.parse(stored) : (window.defaultColConfig[tableId] || {});
};

window.saveColumnConfig = function (tableId, config) {
    localStorage.setItem(`col_config_${tableId}`, JSON.stringify(config));
    window.defaultColConfig[tableId] = config;
};

window.isColVisible = function (tableId, index) {
    const config = window.getColumnConfig(tableId);
    return config[index] !== false;
};

window.openColumnManager = function (tableId, headers) {
    const colManagerPanel = document.getElementById('column-manager-panel');
    const colList = document.getElementById('column-list');
    if (!colManagerPanel || !colList) return;

    colList.innerHTML = '';
    const config = window.getColumnConfig(tableId);

    headers.forEach((header, index) => {
        const isVisible = config[index] !== false;
        const div = document.createElement('div');
        div.className = 'flex items-center space-x-2';
        div.innerHTML = `
            <input type="checkbox" id="col_toggle_${index}" ${isVisible ? 'checked' : ''} class="rounded text-emerald-500 focus:ring-emerald-500 bg-slate-700 border-slate-600">
            <label for="col_toggle_${index}" class="text-sm text-slate-300 cursor-pointer select-none">${header}</label>
        `;
        div.querySelector('input').addEventListener('change', (e) => {
            config[index] = e.target.checked;
            window.saveColumnConfig(tableId, config);

            if (tableId === 'backupsTable' && typeof window.renderBackupsTable === 'function') window.renderBackupsTable();
            else if (tableId === 'restoresTable' && typeof window.renderRestoresTable === 'function') window.renderRestoresTable();
            else if (tableId === 'migrationsTable' && typeof window.renderMigrationsTable === 'function') window.renderMigrationsTable();
        });
        colList.appendChild(div);
    });
    colManagerPanel.classList.add('open');
};

document.addEventListener('DOMContentLoaded', () => {
    const closeColManagerBtn = document.getElementById('close-col-manager');
    const colManagerPanel = document.getElementById('column-manager-panel');
    if (closeColManagerBtn && colManagerPanel) {
        closeColManagerBtn.addEventListener('click', () => colManagerPanel.classList.remove('open'));
    }
});

// --- Helper para validação de Mascaramento vs Ambiente ---
window.updateMaskingAvailability = function (serverSelectId, checkboxId) {
    const serverSelect = document.getElementById(serverSelectId);
    const checkbox = document.getElementById(checkboxId);
    if (!serverSelect || !checkbox) return;

    const serverId = serverSelect.value;
    const server = window.jinjaData && window.jinjaData.servers ? window.jinjaData.servers[serverId] : null;
    const label = checkbox.nextElementSibling;

    if (server && (server.environment === 'Production' || server.environment === 'PRD' || server.environment === 'PR')) {
        checkbox.checked = false;
        checkbox.disabled = true;
        if (label) {
            label.classList.add('text-slate-500');
            label.classList.remove('text-slate-300');
            label.textContent = "Aplicar Mascaramento (Indisponível em Produção)";
        }
    } else {
        checkbox.disabled = false;
        if (label) {
            label.classList.remove('text-slate-500');
            label.classList.add('text-slate-300');
            label.textContent = "Aplicar Mascaramento de Dados (Apenas Servidores Dev)";
        }
    }
};

// --- Função para Atualizar UI baseada no Tipo de Banco ---
window.updateUIForServerType = function (serverId, formType) {
    if (!serverId || !window.jinjaData || !window.jinjaData.servers || !window.jinjaData.servers[serverId]) return;
    const server = window.jinjaData.servers[serverId];
    const isSql = server.db_type === 'sqlserver';
    const isMysql = ['mysql', 'mariadb'].includes(server.db_type);

    function toggleDisplay(elementId, show) {
        const el = document.getElementById(elementId);
        if (el) {
            if (show) el.classList.remove('hidden');
            else el.classList.add('hidden');
        }
    }

    if (formType === 'backup') {
        toggleDisplay('bkp_mode_div', !isSql);
        toggleDisplay('bkp_compression_div', !isSql);
        toggleDisplay('bkp_encryption_div', !isSql);
        toggleDisplay('bkp_mode_sql_div', isSql);

        if (isMysql) {
            const physicalRadio = document.querySelector('#bkp_mode_div input[value="physical"]');
            if (physicalRadio) physicalRadio.closest('label').classList.add('hidden');

            const walRadio = document.querySelector('#bkp_mode_div input[value="wal"]');
            if (walRadio) walRadio.closest('label').classList.add('hidden');

            const logicalRadio = document.querySelector('#bkp_mode_div input[value="logical"]');
            if (logicalRadio) {
                const labelSpan = logicalRadio.nextElementSibling;
                if (labelSpan) labelSpan.textContent = 'Lógico (mysqldump)';
                logicalRadio.checked = true;
            }

            const helpText = document.querySelector('#bkp_mode_div p');
            if (helpText) helpText.classList.add('hidden');

            const zstdOption = document.querySelector('#bkp_compression_div option[value="zstd"]');
            if (zstdOption) zstdOption.textContent = 'ZSTD (Alta Performance)';
        } else if (!isSql) {
            const physicalRadio = document.querySelector('#bkp_mode_div input[value="physical"]');
            if (physicalRadio) physicalRadio.closest('label').classList.remove('hidden');

            const walRadio = document.querySelector('#bkp_mode_div input[value="wal"]');
            if (walRadio) walRadio.closest('label').classList.remove('hidden');

            const logicalRadio = document.querySelector('#bkp_mode_div input[value="logical"]');
            if (logicalRadio) {
                const labelSpan = logicalRadio.nextElementSibling;
                if (labelSpan) labelSpan.textContent = 'Lógico (pg_dump)';
            }

            const helpText = document.querySelector('#bkp_mode_div p');
            if (helpText) helpText.classList.remove('hidden');

            const zstdOption = document.querySelector('#bkp_compression_div option[value="zstd"]');
            if (zstdOption) zstdOption.textContent = 'ZSTD (Alta Performance - Requer PG 16+)';
        }

        if (isSql) {
            const sqlRadios = document.querySelectorAll('#bkp_mode_sql_div input[type="radio"]');
            if (!Array.from(sqlRadios).some(r => r.checked) && sqlRadios.length > 0) sqlRadios[0].checked = true;
        } else if (!isMysql) {
            const pgRadios = document.querySelectorAll('#bkp_mode_div input[type="radio"]');
            if (!Array.from(pgRadios).some(r => r.checked) && pgRadios.length > 0) pgRadios[0].checked = true;
        }
    } else if (formType === 'restore') {
        toggleDisplay('restore_version_div', !isSql && !isMysql);
        toggleDisplay('restore_version_div_input', !isSql && !isMysql);
        toggleDisplay('restore_pitr_time_div', !isMysql);
        toggleDisplay('restore_pitr_action_div', !isMysql);
        toggleDisplay('restore_masking_div', !isSql && !isMysql);
        toggleDisplay('restore_sql_info_div', isSql);
    } else if (formType === 'migration_source') {
        toggleDisplay('mig_source_version_div', !isSql && !isMysql);
    } else if (formType === 'migration_dest') {
        toggleDisplay('mig_dest_version_div', !isSql && !isMysql);
        toggleDisplay('mig_masking_div', !isSql && !isMysql);
    } else if (formType === 'schedule') {
        toggleDisplay('schedule_mode_div', !isSql);
        toggleDisplay('schedule_compression_div', !isSql);
        toggleDisplay('schedule_version_div', !isSql && !isMysql);
        toggleDisplay('schedule_encryption_div', !isSql);
        toggleDisplay('schedule_sql_info_div', isSql);

        const isPostgres = server.db_type === 'postgres';
        const activeModeRadio = document.querySelector('.schedule-mode:checked');
        const isPhysical = activeModeRadio && activeModeRadio.value === 'physical';
        toggleDisplay('schedule_backup_type_div', isSql || (isPostgres && isPhysical));
    }
};

// --- Dropdowns population Logic ---
window.populateDbDropdown = async function (serverSelect, dbSelect, callback = null) {
    const serverId = serverSelect.value;
    dbSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Carregando...</option>';
    dbSelect.disabled = true;

    if (!serverId) {
        dbSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione um servidor primeiro</option>';
        return;
    }

    const modeRadio = document.querySelector('input[name="mode"]:checked');
    const currentMode = modeRadio ? modeRadio.value : null;
    const dbContainer = dbSelect.closest('div');

    if (currentMode === 'physical' || currentMode === 'wal') {
        dbSelect.innerHTML = '<option value="ALL">Todos (Cluster Completo)</option>';
        if (dbContainer) dbContainer.classList.add('hidden');
        return;
    } else {
        if (dbContainer) dbContainer.classList.remove('hidden');
    }

    try {
        const response = await fetch(`/api/databases/${serverId}`);
        if (!response.ok) throw new Error(`Erro na rede: ${response.statusText}`);
        const data = await response.json();
        if (data.error) throw new Error(data.error);

        dbSelect.innerHTML = '<option value="" disabled selected>Selecione a base de dados</option>';
        data.forEach(dbName => {
            dbSelect.appendChild(new Option(dbName, dbName));
        });
        dbSelect.disabled = false;
        if (callback) callback();

    } catch (error) {
        console.error('Erro ao carregar bases de dados:', error);
        dbSelect.innerHTML = `<option class="text-red-400" value="" disabled selected>Erro ao carregar</option>`;
        dbSelect.disabled = true;
    }
};

window.populateSchemaDropdown = async function (serverId, dbName, schemaSelect, callback = null) {
    schemaSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Carregando...</option>';
    schemaSelect.disabled = true;

    const exportTableSelect = document.getElementById('export_table');
    if (exportTableSelect) {
        exportTableSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione um schema</option>';
        exportTableSelect.disabled = true;
    }

    if (!serverId || !dbName) {
        schemaSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione uma base</option>';
        return;
    }

    try {
        const response = await fetch(`/api/schemas/${serverId}/${dbName}`);
        if (!response.ok) throw new Error('Erro ao buscar schemas.');
        const schemas = await response.json();
        if (schemas.error) throw new Error(schemas.error);

        schemaSelect.innerHTML = '<option value="" disabled selected>Selecione o schema</option>';
        schemas.forEach(schemaName => {
            schemaSelect.appendChild(new Option(schemaName, schemaName));
        });
        schemaSelect.disabled = false;
        if (callback) callback();
    } catch (error) {
        schemaSelect.innerHTML = `<option class="text-red-400" value="" disabled selected>Erro ao carregar</option>`;
    }
};

window.populateTableDropdown = async function (serverId, dbName, schemaName, tableSelect, callback = null) {
    tableSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Carregando...</option>';
    tableSelect.disabled = true;

    if (!serverId || !dbName) {
        tableSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione uma base</option>';
        return;
    }

    try {
        const response = await fetch(`/api/tables/${serverId}/${dbName}/${schemaName}`);
        if (!response.ok) throw new Error('Erro ao buscar tabelas.');
        const tables = await response.json();
        if (tables.error) throw new Error(tables.error);

        tableSelect.innerHTML = '<option value="" disabled selected>Selecione a tabela</option>';
        tables.forEach(tableName => {
            tableSelect.appendChild(new Option(tableName, tableName));
        });
        tableSelect.disabled = false;
        if (callback) callback();
    } catch (error) {
        tableSelect.innerHTML = `<option class="text-red-400" value="" disabled selected>Erro ao carregar</option>`;
    }
};

// --- Helper simples para Markdown ---
window.simpleMarkdown = function (text, isDark = false) {
    if (!text) return '';
    const strongClass = isDark ? 'text-white' : 'text-gray-900';
    const liClass = isDark ? 'text-slate-300' : 'text-gray-700';
    const h3Class = isDark ? 'text-purple-400' : 'text-purple-600';
    const h4Class = isDark ? 'text-cyan-400' : 'text-emerald-600';

    let html = text.replace(/\*\*(.*?)\*\*/g, `<strong class="${strongClass}">$1</strong>`);
    html = html.replace(/^- (.*)/gm, `<li class="ml-4 ${liClass}">$1</li>`);
    html = html.replace(/### (.*)/g, `<h3 class="text-lg font-bold ${h3Class} mt-4 mb-2">$1</h3>`);
    html = html.replace(/(\d)\. (.*)/g, `<h4 class="font-semibold mt-2 ${h4Class}">$1. $2</h4>`);
    return html.replace(/\n/g, '<br>');
};

// --- Monitoramento via SSE (Server-Sent Events) ---
window.monitorBackupProgress = function (taskId) {
    if (!taskId) return;
    if (!window.__activeProgressStreams) window.__activeProgressStreams = {};
    if (window.__activeProgressStreams[taskId]) return;

    const eventSource = new EventSource(`/progress/${taskId}`);
    window.__activeProgressStreams[taskId] = eventSource;

    eventSource.onmessage = function (event) {
        const taskData = JSON.parse(event.data);

        if (taskData.type === 'backup') {
            const backupIndex = window.backupsData.findIndex(b => b.id === taskData.id);
            if (backupIndex !== -1) {
                window.backupsData[backupIndex] = { ...window.backupsData[backupIndex], ...taskData };
                if (window.renderBackupsTable) window.renderBackupsTable();
            }
        } else if (taskData.type === 'restore') {
            const restoreIndex = window.restoresData.findIndex(r => r.id === taskData.id);
            if (restoreIndex !== -1) {
                window.restoresData[restoreIndex] = { ...window.restoresData[restoreIndex], ...taskData };
                if (window.renderRestoresTable) window.renderRestoresTable();
            }
        } else if (taskData.type === 'migration') {
            const migrationIndex = window.migrationsData.findIndex(m => m.id === taskData.id);
            if (migrationIndex !== -1) {
                window.migrationsData[migrationIndex] = { ...window.migrationsData[migrationIndex], ...taskData };
                if (window.renderMigrationsTable) window.renderMigrationsTable();
                if (window.renderDataMigrationsTable) window.renderDataMigrationsTable();
            }
        } else if (taskData.type === 'export') {
            if (!window.tableExportsData) window.tableExportsData = [];
            const exportIndex = window.tableExportsData.findIndex(e => e.id === taskData.id || e.task_id === taskData.task_id);
            if (exportIndex !== -1) {
                window.tableExportsData[exportIndex] = { ...window.tableExportsData[exportIndex], ...taskData };
            } else {
                window.tableExportsData.unshift(taskData);
            }
            if (window.renderExportsTable) window.renderExportsTable();
            if (window.renderConsoleExportsHistory) window.renderConsoleExportsHistory();
        } else if (taskData.type === 'explorer') {
            if (window.activeExplorersData) {
                const explorerIndex = window.activeExplorersData.findIndex(e => e.id === taskData.id);
                if (explorerIndex !== -1) {
                    window.activeExplorersData[explorerIndex] = { ...window.activeExplorersData[explorerIndex], ...taskData };
                    if (window.renderActiveExplorersTable) window.renderActiveExplorersTable();
                }
            }
        }

        if (['Success', 'Failed', 'Cancelled', 'Not Found', 'Ready', 'Terminated'].includes(taskData.status)) {
            eventSource.close();
            if (window.__activeProgressStreams && window.__activeProgressStreams[taskId] === eventSource) {
                delete window.__activeProgressStreams[taskId];
            }
        }
    };
    eventSource.onerror = function () {
        eventSource.close();
        if (window.__activeProgressStreams && window.__activeProgressStreams[taskId] === eventSource) {
            delete window.__activeProgressStreams[taskId];
        }
    };
};

// --- Tab Switching and Initialization Logic ---
window.showTab = function (tabId) {
    const tabs = document.querySelectorAll('.tab-button');
    const tabContents = document.querySelectorAll('[data-tab-content]');

    tabContents.forEach(tc => tc.classList.add('hidden'));
    const targetContent = document.querySelector(tabId);
    if (targetContent) targetContent.classList.remove('hidden');

    tabs.forEach(t => {
        t.classList.remove('active');
        t.classList.add('text-slate-400');
    });

    const targetTab = document.querySelector(`[data-tab='${tabId}']`);
    if (targetTab) {
        targetTab.classList.add('active');
        targetTab.classList.remove('text-slate-400');
        localStorage.setItem('activeTab', tabId);

        const shouldLoadBackups = tabId === '#backupsTab' || tabId === 'backups';
        if (shouldLoadBackups) {
            if (typeof window.fetchBackups === 'function') {
                window.fetchBackups(1);
            } else if (typeof window.renderBackupsTable === 'function') {
                window.renderBackupsTable(1);
            }
        }

        if (typeof window.initAllDockablePanels === 'function') {
            setTimeout(window.initAllDockablePanels, 10);
        }
    }

    if (tabId === '#sqlConsoleTab' && window.sqlEditor) {
        setTimeout(() => window.sqlEditor.refresh(), 50);
    }
};

window.initializeActiveTab = function () {
    const savedTab = localStorage.getItem('activeTab');
    const firstVisibleTab = document.querySelector('.tab-button');

    if (savedTab && document.querySelector(`[data-tab='${savedTab}']`)) {
        window.showTab(savedTab);
    } else if (firstVisibleTab) {
        window.showTab(firstVisibleTab.dataset.tab);
    }
};

// --- Dockable Collapsible Lateral Panels System ---
window.setupDockablePanel = function (options) {
    const {
        storageKey,
        wrapperId,
        formId,
        contentId,
        triggerId,
        mobileTriggerId,
        pinBtnId,
        collapseBtnId,
        backdropId,
        defaultPinned = true
    } = options;

    const wrapper = document.getElementById(wrapperId);
    const form = document.getElementById(formId);
    const content = document.getElementById(contentId);
    const trigger = document.getElementById(triggerId);
    const mobileTrigger = mobileTriggerId ? document.getElementById(mobileTriggerId) : null;
    const pinBtn = document.getElementById(pinBtnId);
    const collapseBtn = document.getElementById(collapseBtnId);
    const backdrop = backdropId ? document.getElementById(backdropId) : null;

    if (!form || !trigger) return;

    // Load state from localStorage
    const savedPinned = localStorage.getItem(`dock_pinned_${storageKey}`);
    const savedCollapsed = localStorage.getItem(`dock_collapsed_${storageKey}`);

    let isPinned = savedPinned !== null ? savedPinned === 'true' : defaultPinned;
    // Se despinado, o padrão é recolhido para maximizar a tabela
    let isCollapsed = savedCollapsed !== null ? savedCollapsed === 'true' : (!isPinned);

    function applyState() {
        if (pinBtn) {
            if (isPinned) {
                pinBtn.classList.add('is-pinned');
                pinBtn.classList.remove('is-unpinned');
                pinBtn.setAttribute('title', 'Painel fixado ao lado (clique para desafixar e minimizar)');
            } else {
                pinBtn.classList.remove('is-pinned');
                pinBtn.classList.add('is-unpinned');
                pinBtn.setAttribute('title', 'Painel desafixado (clique para fixar ao lado)');
            }
        }

        if (isPinned) {
            // MODO FIXO: o painel fica na lateral dividindo a tela
            if (backdrop) backdrop.classList.add('hidden');
            form.classList.remove('dock-floating-drawer');

            if (isCollapsed) {
                form.classList.add('hidden');
                trigger.classList.remove('hidden');
                trigger.classList.add('flex');
                if (mobileTrigger) mobileTrigger.classList.remove('hidden');
            } else {
                form.classList.remove('hidden');
                trigger.classList.add('hidden');
                trigger.classList.remove('flex');
                if (mobileTrigger) mobileTrigger.classList.add('hidden');
            }
        } else {
            // MODO DESAFIXADO: se minimizado, esconde; se aberto, flutua sobre a tela
            if (isCollapsed) {
                if (backdrop) backdrop.classList.add('hidden');
                form.classList.add('hidden');
                form.classList.remove('dock-floating-drawer');
                trigger.classList.remove('hidden');
                trigger.classList.add('flex');
                if (mobileTrigger) mobileTrigger.classList.remove('hidden');
            } else {
                // Abre como Floating Drawer sem espremer as tabelas!
                trigger.classList.add('hidden');
                trigger.classList.remove('flex');
                if (mobileTrigger) mobileTrigger.classList.add('hidden');
                form.classList.remove('hidden');
                form.classList.add('dock-floating-drawer');
                if (backdrop) backdrop.classList.remove('hidden');
            }
        }

        localStorage.setItem(`dock_pinned_${storageKey}`, isPinned);
        localStorage.setItem(`dock_collapsed_${storageKey}`, isCollapsed);
    }

    if (pinBtn) {
        pinBtn.onclick = function (e) {
            e.preventDefault();
            e.stopPropagation();
            isPinned = !isPinned;
            if (!isPinned) {
                isCollapsed = true;
            } else {
                isCollapsed = false;
            }
            applyState();
        };
    }

    if (collapseBtn) {
        collapseBtn.onclick = function (e) {
            e.preventDefault();
            e.stopPropagation();
            isCollapsed = true;
            applyState();
        };
    }

    trigger.onclick = function (e) {
        e.preventDefault();
        isCollapsed = false;
        applyState();
    };

    if (mobileTrigger) {
        mobileTrigger.onclick = function (e) {
            e.preventDefault();
            isCollapsed = false;
            applyState();
        };
    }

    if (backdrop) {
        backdrop.onclick = function (e) {
            e.preventDefault();
            if (!isPinned && !isCollapsed) {
                isCollapsed = true;
                applyState();
            }
        };
    }

    applyState();
};

window.initAllDockablePanels = function () {
    // 1. Move DB (Clonagem)
    window.setupDockablePanel({
        storageKey: 'clone_db',
        wrapperId: 'mig-layout-wrapper',
        formId: 'mig-form-panel',
        contentId: 'mig-content-panel',
        triggerId: 'mig-collapsed-trigger',
        mobileTriggerId: 'mig-collapsed-mobile-trigger',
        pinBtnId: 'mig-pin-btn',
        collapseBtnId: 'mig-collapse-btn',
        backdropId: 'mig-panel-backdrop',
        defaultPinned: true
    });

    // 2. Backup
    window.setupDockablePanel({
        storageKey: 'backup',
        wrapperId: 'backup-layout-wrapper',
        formId: 'backup-form-panel',
        contentId: 'backup-content-panel',
        triggerId: 'backup-collapsed-trigger',
        mobileTriggerId: 'backup-collapsed-mobile-trigger',
        pinBtnId: 'backup-pin-btn',
        collapseBtnId: 'backup-collapse-btn',
        backdropId: 'backup-panel-backdrop',
        defaultPinned: true
    });

    // 3. Restore
    window.setupDockablePanel({
        storageKey: 'restore',
        wrapperId: 'restore-layout-wrapper',
        formId: 'restore-form-panel',
        contentId: 'restore-content-panel',
        triggerId: 'restore-collapsed-trigger',
        mobileTriggerId: 'restore-collapsed-mobile-trigger',
        pinBtnId: 'restore-pin-btn',
        collapseBtnId: 'restore-collapse-btn',
        backdropId: 'restore-panel-backdrop',
        defaultPinned: true
    });
};

document.addEventListener('DOMContentLoaded', () => {
    const tabs = document.querySelectorAll('.tab-button');
    tabs.forEach(tab => {
        tab.classList.add('text-slate-400', 'hover:text-slate-200');
        tab.addEventListener('click', () => {
            window.showTab(tab.dataset.tab);
        });
    });

    // Inicializa painéis acopláveis
    if (typeof window.initAllDockablePanels === 'function') {
        window.initAllDockablePanels();
    }
});