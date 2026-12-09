function escapeHtml(unsafe) {
    return (unsafe || "").toString()
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

document.addEventListener('DOMContentLoaded', function () {
    const DEBOUNCE_DELAY = 300;

    const sqlServerSelect = document.getElementById('sql_server_select');
    const sqlDatabaseSelect = document.getElementById('sql_database_select') || document.getElementById('sql_db_select');
    const sqlQueryTextarea = document.getElementById('sql_query_textarea') || document.getElementById('sql-query-editor');
    const executeSqlBtn = document.getElementById('execute_sql_btn') || document.getElementById('btn_execute_sql');
    const sqlResultsContainer = document.getElementById('sql_results_container') || document.getElementById('sql-results-container');
    const sqlResultsOutput = document.getElementById('sql_results_output') || document.getElementById('sql-results-body');
    const sqlErrorOutput = document.getElementById('sql_error_output');
    const sqlResultsHead = document.getElementById('sql_results_head') || document.getElementById('sql-results-head');
    const objectExplorerTree = document.getElementById('object-explorer-tree');
    const tabResultsBtn = document.getElementById('tab-results');
    const tabMessagesBtn = document.getElementById('tab-messages');

    // --- Lógica de Autocomplete Inteligente (CodeMirror) ---
    window.sqlAutocompleteTables = {};

    function updateSqlEditorHints() {
        if (window.sqlEditor) {
            window.sqlEditor.setOption("hintOptions", { tables: window.sqlAutocompleteTables });

            if (!window.sqlEditor._autocompleteAttached) {
                window.sqlEditor.on('keyup', function (cm, event) {
                    if (!cm.state.completionActive && event.keyCode !== 13 && event.keyCode !== 8 && event.keyCode !== 27 &&
                        (event.keyCode === 190 || (event.keyCode >= 65 && event.keyCode <= 90))) {
                        CodeMirror.commands.autocomplete(cm, null, { completeSingle: false });
                    }
                });
                window.sqlEditor._autocompleteAttached = true;
            }
        }
    }

    window.sqlEditor = null;
    if (sqlQueryTextarea && !window.sqlEditor) {
        window.sqlEditor = CodeMirror.fromTextArea(sqlQueryTextarea, {
            mode: 'text/x-sql',
            theme: 'darcula',
            lineNumbers: true,
            indentWithTabs: true,
            smartIndent: true,
            lineWrapping: true,
            matchBrackets: true,
            autofocus: true,
            extraKeys: { "Ctrl-Space": "autocomplete" }
        });
        window.sqlEditor.setSize("100%", "100%");
        window.sqlEditor.on('change', () => {
            window.sqlEditor.save();
            checkSqlConsoleForm();
        });
    }

    function switchSqlTab(tab) {
        if (tab === 'results') {
            if (tabResultsBtn) {
                tabResultsBtn.classList.add('text-gray-300', 'bg-[#1e1e1e]', 'border-blue-500');
                tabResultsBtn.classList.remove('text-gray-400', 'border-transparent');
            }
            if (tabMessagesBtn) {
                tabMessagesBtn.classList.add('text-gray-400', 'border-transparent');
                tabMessagesBtn.classList.remove('text-gray-300', 'bg-[#1e1e1e]', 'border-blue-500');
            }
            if (sqlResultsContainer) sqlResultsContainer.classList.remove('hidden');
            if (sqlErrorOutput) sqlErrorOutput.classList.add('hidden');
        } else {
            if (tabMessagesBtn) {
                tabMessagesBtn.classList.add('text-gray-300', 'bg-[#1e1e1e]', 'border-blue-500');
                tabMessagesBtn.classList.remove('text-gray-400', 'border-transparent');
            }
            if (tabResultsBtn) {
                tabResultsBtn.classList.add('text-gray-400', 'border-transparent');
                tabResultsBtn.classList.remove('text-gray-300', 'bg-[#1e1e1e]', 'border-blue-500');
            }
            if (sqlErrorOutput) sqlErrorOutput.classList.remove('hidden');
            if (sqlResultsContainer) sqlResultsContainer.classList.add('hidden');
        }
    }

    if (tabResultsBtn) tabResultsBtn.addEventListener('click', () => switchSqlTab('results'));
    if (tabMessagesBtn) tabMessagesBtn.addEventListener('click', () => switchSqlTab('messages'));

    function checkSqlConsoleForm() {
        const queryVal = window.sqlEditor ? window.sqlEditor.getValue() : (sqlQueryTextarea ? sqlQueryTextarea.value : '');
        const isComplete = sqlServerSelect && sqlDatabaseSelect && sqlServerSelect.value && sqlDatabaseSelect.value && queryVal.trim();
        if (executeSqlBtn) executeSqlBtn.disabled = !isComplete;
    }

    let contextMenu = document.getElementById('explorer-context-menu');
    if (!contextMenu) {
        contextMenu = document.createElement('div');
        contextMenu.id = 'explorer-context-menu';
        contextMenu.className = 'hidden absolute z-50 bg-gray-800 border border-gray-600 rounded shadow-lg text-sm text-gray-300 w-48 py-1';
        contextMenu.innerHTML = `
            <button class="w-full text-left px-4 py-2 hover:bg-teal-600 hover:text-white transition-colors" data-action="SELECT">Gerar SELECT</button>
            <button class="w-full text-left px-4 py-2 hover:bg-teal-600 hover:text-white transition-colors" data-action="INSERT">Gerar INSERT</button>
            <button class="w-full text-left px-4 py-2 hover:bg-teal-600 hover:text-white transition-colors" data-action="UPDATE">Gerar UPDATE</button>
            <button class="w-full text-left px-4 py-2 hover:bg-teal-600 hover:text-white transition-colors" data-action="DELETE">Gerar DELETE</button>
            <button class="w-full text-left px-4 py-2 hover:bg-teal-600 hover:text-white transition-colors" data-action="count_rows">Count Rows</button>
            <button class="w-full text-left px-4 py-2 hover:bg-teal-600 hover:text-white transition-colors border-t border-gray-600 mt-1 pt-2" data-action="export">Exportar Dados</button>
        `;
        document.body.appendChild(contextMenu);
    }

    let currentNodeData = null;

    document.addEventListener('click', (e) => {
        if (contextMenu && !contextMenu.contains(e.target)) {
            contextMenu.classList.add('hidden');
        }
    });

    contextMenu.addEventListener('click', async (e) => {
        if (!currentNodeData) return;
        const action = e.target.getAttribute('data-action');
        contextMenu.classList.add('hidden');

        const schema = currentNodeData.schema;
        const table = currentNodeData.name;
        const serverId = currentNodeData.serverId;
        const dbName = currentNodeData.dbName;

        const option = sqlServerSelect.options[sqlServerSelect.selectedIndex];
        const dbType = option ? (option.getAttribute('data-db-type') || 'postgres').toLowerCase() : 'postgres';

        let query = '';

        if (['SELECT', 'INSERT', 'UPDATE', 'DELETE'].includes(action)) {
            if (typeof SqlQueryGenerator !== 'undefined') {
                query = await SqlQueryGenerator.generateFromBackend(serverId, dbName, schema, table, action);
                if (query) {
                    if (action === 'SELECT' && window.sqlEditor) {
                        window.sqlEditor.setValue(query);
                    } else if (action === 'SELECT' && sqlQueryTextarea) {
                        sqlQueryTextarea.value = query;
                    } else {
                        SqlQueryGenerator.insertIntoEditor(query);
                    }
                    if (action === 'SELECT') {
                        setTimeout(() => { if (executeSqlBtn) executeSqlBtn.click(); }, 100);
                    }
                }
            } else {
                alert('Módulo SqlQueryGenerator não carregado no HTML.');
            }
        } else if (action === 'count_rows') {
            const hasSchema = schema && schema.trim() !== '';
            if (dbType === 'sqlserver') {
                query = hasSchema ? `SELECT COUNT(*) FROM [${schema}].[${table}];` : `SELECT COUNT(*) FROM [${table}];`;
            } else if (dbType === 'mysql' || dbType === 'mariadb') {
                query = hasSchema ? `SELECT COUNT(*) FROM \`${schema}\`.\`${table}\`;` : `SELECT COUNT(*) FROM \`${table}\`;`;
            } else {
                query = hasSchema ? `SELECT COUNT(*) FROM "${schema}"."${table}";` : `SELECT COUNT(*) FROM "${table}";`;
            }

            if (window.sqlEditor) window.sqlEditor.setValue(query);
            else if (sqlQueryTextarea) sqlQueryTextarea.value = query;

            setTimeout(() => { if (executeSqlBtn) executeSqlBtn.click(); }, 100);
        } else if (action === 'export') {
            const exportModal = document.getElementById('console-export-modal');
            if (exportModal) {
                const safeSchema = schema && schema.trim() !== '' ? schema.trim() : (dbType === 'sqlserver' ? 'dbo' : 'public');
                document.getElementById('console-export-server').value = serverId;
                document.getElementById('console-export-db').value = dbName;
                document.getElementById('console-export-schema').value = safeSchema;
                document.getElementById('console-export-table').value = table;
                document.getElementById('console-export-table-name').textContent = `${safeSchema}.${table}`;
                exportModal.classList.remove('hidden');
            } else {
                if (window.showToast) window.showToast('Módulo de exportação não carregado.', 'error');
            }
        }
    });

    const sqlAbort = { controller: null };
    const debouncedLoadSqlDbs = window.debounce ? window.debounce((value) => window.loadDatabases(value, sqlDatabaseSelect, sqlAbort), DEBOUNCE_DELAY) : function () { };

    if (sqlServerSelect && sqlDatabaseSelect) {
        sqlServerSelect.addEventListener('change', (e) => {
            debouncedLoadSqlDbs(e.target.value);
            if (objectExplorerTree) {
                objectExplorerTree.innerHTML = '<p class="text-gray-500 italic mt-2 text-center">Selecione um banco.</p>';
            }
            checkSqlConsoleForm();
        });

        sqlDatabaseSelect.addEventListener('change', (e) => {
            checkSqlConsoleForm();
            const serverId = sqlServerSelect.value;
            const dbName = e.target.value;
            if (serverId && dbName && objectExplorerTree) {
                window.sqlAutocompleteTables = {};
                updateSqlEditorHints();
                buildSSMSTree(serverId, dbName);
            }
        });
    }

    function buildSSMSTree(serverId, dbName) {
        objectExplorerTree.innerHTML = '<p class="text-blue-400 animate-pulse mt-2 text-center">Conectando...</p>';

        fetch(`/api/schemas/${serverId}/${dbName}`)
            .then(response => response.json())
            .then(schemas => {
                if (schemas.error) throw new Error(schemas.error);
                objectExplorerTree.innerHTML = '';
                const ul = document.createElement('ul');
                ul.className = 'list-none p-0 whitespace-nowrap';

                const dbLi = document.createElement('li');
                dbLi.className = 'mt-1';
                dbLi.innerHTML = `<div class="flex items-center text-gray-200 font-bold py-1"><span class="mr-1">🗄️</span> ${dbName}</div>`;

                const schemaUl = document.createElement('ul');
                schemaUl.className = 'list-none pl-3 border-l border-gray-700 ml-1.5';

                schemas.forEach(schemaName => {
                    const li = document.createElement('li');
                    const header = document.createElement('div');
                    header.className = 'flex items-center text-gray-300 cursor-pointer hover:bg-[#2a2d2e] py-1';
                    header.innerHTML = `<span class="toggle-icon w-4 text-center transition-transform duration-200">▶</span><span class="mr-1 text-blue-400">📁</span><span>${escapeHtml(schemaName)}</span>`;

                    const childrenContainer = document.createElement('div');
                    childrenContainer.className = 'hidden pl-3 border-l border-gray-700 ml-2';

                    const folders = [
                        { name: 'Tables', type: 'tables', icon: '📄' },
                        { name: 'Views & Mat. Views', type: 'views', icon: '👁️' }
                    ];

                    folders.forEach(f => {
                        const fHeader = document.createElement('div');
                        fHeader.className = 'flex items-center text-gray-300 cursor-pointer hover:bg-[#2a2d2e] py-1 mt-0.5';
                        fHeader.innerHTML = `<span class="toggle-icon w-4 text-center transition-transform duration-200">▶</span><span class="mr-1 text-blue-400">📁</span><span>${f.name}</span>`;
                        const fContainer = document.createElement('div');
                        fContainer.className = 'hidden';

                        fHeader.addEventListener('click', (e) => {
                            e.stopPropagation();
                            toggleAndLoadTreeItems(fHeader, fContainer, serverId, dbName, schemaName, f.type, f.icon);
                        });
                        childrenContainer.appendChild(fHeader);
                        childrenContainer.appendChild(fContainer);
                    });

                    header.addEventListener('click', (e) => {
                        e.stopPropagation();
                        const icon = header.querySelector('.toggle-icon');
                        if (childrenContainer.classList.contains('hidden')) {
                            childrenContainer.classList.remove('hidden');
                            icon.style.transform = 'rotate(90deg)';
                        } else {
                            childrenContainer.classList.add('hidden');
                            icon.style.transform = 'rotate(0deg)';
                        }
                    });

                    li.appendChild(header);
                    li.appendChild(childrenContainer);
                    schemaUl.appendChild(li);
                });
                dbLi.appendChild(schemaUl);
                ul.appendChild(dbLi);
                objectExplorerTree.appendChild(ul);
            })
            .catch(error => {
                objectExplorerTree.innerHTML = `<p class="text-red-400 text-xs p-2">Erro: ${error.message}</p>`;
            });
    }

    function toggleAndLoadTreeItems(header, container, serverId, dbName, schemaName, type, iconObj) {
        const icon = header.querySelector('.toggle-icon');

        if (!container.classList.contains('hidden')) {
            container.classList.add('hidden');
            icon.style.transform = 'rotate(0deg)';
            return;
        }

        container.classList.remove('hidden');
        icon.style.transform = 'rotate(90deg)';

        if (container.innerHTML !== '') return;

        container.innerHTML = '<p class="text-blue-400 text-xs ml-6 py-1 animate-pulse">Carregando...</p>';

        fetch(`/api/${type}/${serverId}/${dbName}/${schemaName}`)
            .then(response => response.json())
            .then(items => {
                if (items.error) throw new Error(items.error);
                container.innerHTML = '';
                const ul = document.createElement('ul');
                ul.className = 'list-none pl-3 border-l border-gray-700 ml-2';

                items.forEach(itemName => {
                    if (type === 'tables') {
                        if (!window.sqlAutocompleteTables[itemName]) {
                            window.sqlAutocompleteTables[itemName] = [];
                        }
                    }

                    const li = document.createElement('li');
                    const tHeader = document.createElement('div');
                    tHeader.className = 'flex items-center text-gray-300 cursor-pointer hover:bg-[#2a2d2e] py-1 whitespace-nowrap';
                    tHeader.innerHTML = `<span class="toggle-icon w-4 text-center transition-transform duration-200 text-gray-500">▶</span><span class="mr-1">${iconObj}</span><span>${escapeHtml(itemName)}</span>`;

                    const tChildren = document.createElement('div');
                    tChildren.className = 'hidden';

                    tHeader.addEventListener('click', (e) => {
                        e.stopPropagation();
                        toggleAndLoadTreeColumns(tHeader, tChildren, serverId, dbName, schemaName, itemName);
                    });

                    tHeader.addEventListener('contextmenu', (e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        if (typeof contextMenu !== 'undefined' && contextMenu) {
                            currentNodeData = {
                                name: itemName,
                                schema: schemaName,
                                serverId: serverId,
                                dbName: dbName
                            };
                            contextMenu.style.left = `${e.pageX}px`;
                            contextMenu.style.top = `${e.pageY}px`;
                            contextMenu.classList.remove('hidden');
                        }
                    });

                    li.appendChild(tHeader);
                    li.appendChild(tChildren);
                    ul.appendChild(li);
                });

                if (type === 'tables') updateSqlEditorHints();

                container.appendChild(ul);
            })
            .catch(error => {
                container.innerHTML = `<p class="text-red-400 text-xs ml-6">Erro: ${error.message}</p>`;
            });
    }

    function toggleAndLoadTreeColumns(header, container, serverId, dbName, schemaName, tableName) {
        const icon = header.querySelector('.toggle-icon');

        if (!container.classList.contains('hidden')) {
            container.classList.add('hidden');
            icon.style.transform = 'rotate(0deg)';
            return;
        }

        container.classList.remove('hidden');
        icon.style.transform = 'rotate(90deg)';
        icon.classList.remove('text-gray-500');
        icon.classList.add('text-gray-300');

        if (container.innerHTML !== '') return;

        container.innerHTML = '<p class="text-blue-400 text-xs ml-6 py-1 animate-pulse">Carregando colunas...</p>';

        fetch(`/api/columns/${serverId}/${dbName}/${schemaName}/${tableName}`)
            .then(response => response.json())
            .then(columns => {
                if (columns.error) throw new Error(columns.error);
                container.innerHTML = '';
                const ul = document.createElement('ul');
                ul.className = 'list-none pl-3 border-l border-gray-700 ml-2';

                window.sqlAutocompleteTables[tableName] = columns.map(c => c.name);
                updateSqlEditorHints();

                columns.forEach(column => {
                    const li = document.createElement('li');
                    li.className = 'text-gray-400 text-xs py-1 flex items-center hover:text-gray-200';
                    li.innerHTML = `<span class="w-4 text-center mr-1">▪</span><span>${escapeHtml(column.name)} <span class="text-blue-300">(${escapeHtml(column.type)})</span></span>`;
                    ul.appendChild(li);
                });
                container.appendChild(ul);
            })
            .catch(error => {
                container.innerHTML = `<p class="text-red-400 text-xs ml-6">Erro: ${error.message}</p>`;
            });
    }

    if (executeSqlBtn) {
        executeSqlBtn.addEventListener('click', async function () {
            executeSqlBtn.disabled = true;
            executeSqlBtn.innerHTML = '<span class="animate-pulse text-yellow-500">Executando...</span>';

            const serverId = sqlServerSelect.value;
            const databaseName = sqlDatabaseSelect.value;
            const query = window.sqlEditor ? window.sqlEditor.getValue().trim() : sqlQueryTextarea.value.trim();
            const startTime = new Date();

            try {
                const response = await fetch('/console_sql/execute_sql', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ server_id: serverId, database_name: databaseName, query: query })
                });

                const result = await response.json();
                const duration = ((new Date() - startTime) / 1000).toFixed(2);

                if (!response.ok || result.status === 'error') {
                    throw new Error(result.message || 'Erro desconhecido ao executar consulta.');
                }

                let msgText = `Commands completed successfully. (Execution time: ${duration}s)\\n`;
                if (result.row_count !== undefined) msgText += `(${result.row_count} rows affected)\\n`;

                if (result.columns && result.rows) {
                    renderSqlResultsGrid(result);
                    if (sqlErrorOutput) sqlErrorOutput.textContent = msgText;
                    switchSqlTab('results');
                } else {
                    if (sqlResultsHead) sqlResultsHead.innerHTML = '';
                    if (sqlResultsOutput) sqlResultsOutput.innerHTML = '';
                    if (sqlErrorOutput) sqlErrorOutput.textContent = msgText;
                    switchSqlTab('messages');
                }

            } catch (error) {
                if (sqlErrorOutput) {
                    sqlErrorOutput.textContent = `Msg 102, Level 15, State 1, Line 1\\n${error.message}`;
                    sqlErrorOutput.classList.add('text-red-400');
                }
                switchSqlTab('messages');
            } finally {
                executeSqlBtn.disabled = false;
                executeSqlBtn.innerHTML = '<svg class="w-3.5 h-3.5 text-green-500" fill="currentColor" viewBox="0 0 20 20"><path d="M4 4l12 6-12 6V4z"></path></svg> Execute (F5)';
            }
        });
    }

    function renderSqlResultsGrid(result) {
        if (!sqlResultsHead || !sqlResultsOutput) return;
        sqlResultsHead.innerHTML = '';
        sqlResultsOutput.innerHTML = '';

        if (result.columns && result.columns.length > 0) {
            const trHead = document.createElement('tr');
            trHead.innerHTML = '<th class="px-2 py-1 bg-[#252526] border border-gray-700 w-8"></th>';
            result.columns.forEach(col => {
                const th = document.createElement('th');
                th.className = 'px-3 py-1 font-semibold text-gray-300 border border-gray-700 bg-[#2d2d30]';
                th.textContent = col;
                trHead.appendChild(th);
            });
            sqlResultsHead.appendChild(trHead);
        }

        if (result.rows && result.rows.length > 0) {
            result.rows.forEach((row, index) => {
                const tr = document.createElement('tr');
                tr.className = 'hover:bg-[#2a2d2e]';

                const tdNum = document.createElement('td');
                tdNum.className = 'px-2 py-1 text-center text-gray-500 bg-[#252526] border border-gray-700 select-none';
                tdNum.textContent = index + 1;
                tr.appendChild(tdNum);

                row.forEach(cell => {
                    const td = document.createElement('td');
                    td.className = 'px-3 py-1 border border-gray-700 text-gray-300 max-w-[300px] truncate';
                    if (cell === null) {
                        td.innerHTML = '<span class="italic text-yellow-600">NULL</span>';
                        td.classList.add('bg-[#2d2d30]');
                    } else {
                        td.textContent = cell;
                    }
                    tr.appendChild(td);
                });
                sqlResultsOutput.appendChild(tr);
            });
        } else {
            sqlResultsOutput.innerHTML = '<tr><td colspan="100%" class="p-3 italic text-gray-500">Zero rows returned.</td></tr>';
        }
    }

    window.addEventListener('keydown', (e) => {
        if (e.key === 'F5') {
            const activeTab = localStorage.getItem('activeTab');
            if ((activeTab === 'sqlConsole' || activeTab === '#sqlConsoleTab') && executeSqlBtn && !executeSqlBtn.disabled) {
                e.preventDefault();
                executeSqlBtn.click();
            }
        }
    });

    if (sqlServerSelect && sqlDatabaseSelect) {
        checkSqlConsoleForm();
    }
});