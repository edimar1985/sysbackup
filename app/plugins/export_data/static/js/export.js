document.addEventListener('DOMContentLoaded', function () {
    const exportServerSelect = document.getElementById('export_server');
    const exportDbSelect = document.getElementById('export_db');
    const exportSchemaSelect = document.getElementById('export_schema');
    const exportTableSelect = document.getElementById('export_table');
    const exportForm = document.getElementById('exportForm');
    const exportsTableBody = document.getElementById('exportsTableBody');

    async function loadExportDatabases() {
        const serverId = exportServerSelect.value;
        exportDbSelect.innerHTML = '<option value="" disabled selected>Carregando...</option>';
        exportDbSelect.disabled = true;
        exportSchemaSelect.innerHTML = '<option value="" disabled selected>Selecione um banco</option>';
        exportSchemaSelect.disabled = true;
        exportTableSelect.innerHTML = '<option value="" disabled selected>Selecione um schema</option>';
        exportTableSelect.disabled = true;

        if (!serverId) return;
        try {
            const res = await fetch(`/api/databases/${serverId}`);
            const dbs = await res.json();
            exportDbSelect.innerHTML = '<option value="" disabled selected>Selecione a base</option>';
            if (!dbs.error) {
                dbs.forEach(db => exportDbSelect.add(new Option(db, db)));
                exportDbSelect.disabled = false;
            } else {
                exportDbSelect.innerHTML = `<option value="" disabled selected>Erro: ${dbs.error}</option>`;
            }
        } catch (err) { exportDbSelect.innerHTML = '<option value="" disabled selected>Erro ao carregar</option>'; }
    }

    async function loadExportSchemas() {
        const serverId = exportServerSelect.value;
        const dbName = exportDbSelect.value;
        exportSchemaSelect.innerHTML = '<option value="" disabled selected>Carregando...</option>';
        exportSchemaSelect.disabled = true;
        exportTableSelect.innerHTML = '<option value="" disabled selected>Selecione um schema</option>';
        exportTableSelect.disabled = true;

        if (!serverId || !dbName) return;
        try {
            const res = await fetch(`/api/schemas/${serverId}/${dbName}`);
            const schemas = await res.json();
            exportSchemaSelect.innerHTML = '<option value="" disabled selected>Selecione o schema</option>';
            if (!schemas.error) {
                schemas.forEach(schema => exportSchemaSelect.add(new Option(schema, schema)));
                exportSchemaSelect.disabled = false;
            } else {
                exportSchemaSelect.innerHTML = `<option value="" disabled selected>Erro: ${schemas.error}</option>`;
            }
        } catch (err) { exportSchemaSelect.innerHTML = '<option value="" disabled selected>Erro ao carregar</option>'; }
    }

    async function loadExportTables() {
        const serverId = exportServerSelect.value;
        const dbName = exportDbSelect.value;
        const schemaName = exportSchemaSelect.value;
        exportTableSelect.innerHTML = '<option value="" disabled selected>Carregando...</option>';
        exportTableSelect.disabled = true;

        if (!serverId || !dbName || !schemaName) return;
        try {
            const res = await fetch(`/api/tables/${serverId}/${dbName}/${schemaName}`);
            const tables = await res.json();
            exportTableSelect.innerHTML = '<option value="" disabled selected>Selecione a tabela</option>';
            if (!tables.error) {
                tables.forEach(table => exportTableSelect.add(new Option(table, table)));
                exportTableSelect.disabled = false;
            } else {
                exportTableSelect.innerHTML = `<option value="" disabled selected>Erro: ${tables.error}</option>`;
            }
        } catch (err) { exportTableSelect.innerHTML = '<option value="" disabled selected>Erro ao carregar</option>'; }
    }

    if (exportServerSelect) exportServerSelect.addEventListener('change', loadExportDatabases);
    if (exportDbSelect) exportDbSelect.addEventListener('change', loadExportSchemas);
    if (exportSchemaSelect) exportSchemaSelect.addEventListener('change', loadExportTables);

    if (exportForm) {
        exportForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            const startExportBtn = document.getElementById('startExportBtn');
            startExportBtn.disabled = true;
            startExportBtn.textContent = 'Exportando...';

            const formData = new FormData(exportForm);
            const data = Object.fromEntries(formData.entries());

            try {
                const response = await fetch('/export_data/export_table', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(data)
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.message || 'Erro no servidor.');

                if (window.showToast) window.showToast('Tarefa de exportação iniciada!', 'success');

                if (window.tableExportsData) {
                    window.tableExportsData.unshift(result.export_details);
                    if (window.renderExportsTable) window.renderExportsTable();
                }
                exportForm.reset();

                if (window.monitorBackupProgress) {
                    window.monitorBackupProgress(result.export_details.task_id);
                }

                exportDbSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione um servidor</option>';
                exportTableSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione uma base</option>';

            } catch (error) {
                if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
            } finally {
                startExportBtn.disabled = false;
                startExportBtn.textContent = 'Exportar Tabela';
            }
        });
    }

    window.renderExportsTable = function () {
        if (!exportsTableBody) return;
        exportsTableBody.innerHTML = '';
        if (!window.tableExportsData || window.tableExportsData.length === 0) {
            exportsTableBody.innerHTML = `<tr><td colspan="6" class="text-center py-4 text-slate-500">Nenhuma exportação encontrada.</td></tr>`;
            return;
        }
        window.tableExportsData.forEach(exp => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';

            let statusBadge = '';
            if (exp.status === 'Success') {
                statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-900/50 text-cyan-400 border border-emerald-700/50">Success</span>`;
            } else if (exp.status === 'Failed') {
                const errSafe = (exp.error_details || 'Erro desconhecido').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '&quot;');
                statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50 cursor-pointer" onclick="alert('Erro na Exportação:\\n\\n' + '${errSafe}')" title="Clique para ver o erro">Failed ℹ️</span>`;
            } else {
                statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">${exp.status}</span>`;
            }

            const downloadLink = exp.status === 'Success'
                ? `<a href="/export_data/download_export/${exp.id}" class="text-blue-400 hover:underline">Download</a>`
                : `<span class="text-slate-500">N/A</span>`;

            row.innerHTML = `
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${exp.created_at}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm">${statusBadge}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${exp.server_name}/${exp.database_name}/${exp.schema_name}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${exp.table_name}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-400" title="${exp.filename}"><div class="truncate max-w-[150px]">${exp.filename}</div></td>
            <td class="px-6 py-4 whitespace-nowrap text-sm">${downloadLink}</td>
        `;
            exportsTableBody.appendChild(row);
        });
    };

    window.renderExportsTable();

    async function loadExportsHistory() {
        try {
            const res = await fetch('/api/table_exports');
            if (res.ok) {
                const data = await res.json();
                if (Array.isArray(data)) {
                    window.tableExportsData = data;
                    window.renderExportsTable();
                }
            } else {
                const err = await res.json().catch(() => ({}));
                if (exportsTableBody) {
                    exportsTableBody.innerHTML = `<tr><td colspan="6" class="text-center py-4 text-red-400">Erro ao carregar exportações: ${err.error || 'HTTP ' + res.status}</td></tr>`;
                }
            }
        } catch (e) {
            console.warn("Aviso ao carregar exportações:", e);
        }
    }
    loadExportsHistory();
});