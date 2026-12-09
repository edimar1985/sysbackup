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

    window.renderDataMigrationsTable = function () {
        if (!dataMigrationsTableBody) return;
        dataMigrationsTableBody.innerHTML = '';

        const dataMigrations = window.migrationsData.filter(m => m.backup_share_path === 'data_migration');

        if (dataMigrations.length === 0) {
            dataMigrationsTableBody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-slate-500">Nenhuma tarefa recente.</td></tr>`;
            return;
        }

        dataMigrations.forEach(mig => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';

            let statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">${mig.status}</span>`;
            if (mig.status === 'Success') {
                statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-900/50 text-cyan-400 border border-emerald-700/50">Success</span>`;
            } else if (mig.status === 'Failed') {
                statusBadge = `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50">Failed</span>`;
            }

            let progress = mig.percentage || 0;
            let progressBar = `
            <div class="w-full bg-slate-800/60 rounded-full h-2.5 dark:bg-slate-800/80 border border-slate-600/50">
                <div class="bg-blue-600 h-2.5 rounded-full transition-all duration-500" style="width: ${progress}%"></div>
            </div>
            <span class="text-xs text-slate-400 mt-1 block">${progress}%</span>
        `;

            row.innerHTML = `
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${escapeHtml(mig.created_at)}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm">${statusBadge}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">
                <div class="flex flex-col">
                    <span class="text-xs text-slate-400">De: ${escapeHtml(mig.source_database_name)}</span>
                    <span class="text-xs text-cyan-400">Para: ${escapeHtml(mig.new_db_name)}</span>
                </div>
            </td>
            <td class="px-6 py-4 whitespace-nowrap text-sm w-1/4">${progressBar}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm">
                ${mig.log_file
                    ? `<a href="/migration_details/${mig.id}" class="text-blue-400 hover:text-blue-300 hover:underline">Ver Detalhes</a> | <a href="/download_migration_log/${mig.id}" class="text-purple-400 hover:text-purple-300 hover:underline">Baixar</a>`
                    : (mig.error_details ? `<span class="text-red-400 font-mono text-xs break-all" title="${escapeHtml(mig.error_details)}">${escapeHtml(mig.error_details.substring(0, 50))}...</span>` : '<span class="text-gray-600">-</span>')
                }
            </td>
        `;
            dataMigrationsTableBody.appendChild(row);
        });
    };

    // ============================================================================
    // LAZY LOADING DAS MIGRAÇÕES VIA API
    // ============================================================================
    const migrationTabBtn = document.getElementById('nav-migration') || document.querySelector('[data-tab="migration"]') || document.querySelector('[data-tab="migrations"]');
    let isFetchingMigrations = false;

    window.loadMigrationsLazy = async function(page = 1, append = false) {
        if (isFetchingMigrations) return;
        isFetchingMigrations = true;
        
        const tbody = migrationsTable ? migrationsTable.querySelector('tbody') : null;

        if (tbody) {
            if (!append) {
                tbody.innerHTML = `<tr><td colspan="8" class="text-center py-10 text-slate-400"><svg class="animate-spin h-8 w-8 text-blue-500 mx-auto mb-3" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg><p class="font-bold text-blue-500">Carregando tarefas da API (Lazy Load)...</p></td></tr>`;
            } else {
                const tr = document.createElement('tr');
                tr.id = "loading-more-migrations";
                tr.innerHTML = '<td colspan="8" class="text-center py-4 text-slate-400"><svg class="animate-spin h-5 w-5 text-blue-500 mx-auto" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg></td>';
                tbody.appendChild(tr);
            }
        }

        try {
            const url = new URL('/api/data/migrations', window.location.origin);
            url.searchParams.append('page', parseInt(page, 10) || 1);
            url.searchParams.append('per_page', 50);
            const response = await fetch(url.toString());
            const data = await response.json();
            
            if (!append) window.migrationsData = data.migrations;
            else window.migrationsData = window.migrationsData.concat(data.migrations);
            
            if(window.renderMigrationsTable) window.renderMigrationsTable();
            if(window.renderDataMigrationsTable) window.renderDataMigrationsTable();

            if (data.current_page < data.total_pages && tbody) {
                const tr = document.createElement('tr');
                tr.id = "load-more-migrations-row";
                const rem = data.total_items - window.migrationsData.length;
                tr.innerHTML = `<td colspan="8" class="text-center py-4 border-t border-slate-700/50"><button type="button" class="px-6 py-2.5 bg-slate-800 hover:bg-slate-700 text-blue-400 rounded-lg border border-slate-600 text-sm font-bold shadow-lg transition-colors" onclick="window.loadMigrationsLazy(${data.current_page + 1}, true)">Carregar Mais Tarefas (${rem} restantes)</button></td>`;
                tbody.appendChild(tr);
            }
        } catch (error) {
            if (!append && tbody) tbody.innerHTML = '<tr><td colspan="8" class="text-center py-4 text-red-400">Erro ao carregar dados da API.</td></tr>';
        } finally {
            isFetchingMigrations = false;
            const loader = document.getElementById('loading-more-migrations');
            if (loader) loader.remove();
        }
    };

    if (migrationTabBtn) {
        migrationTabBtn.addEventListener('click', () => {
            window.loadMigrationsLazy(1, false);
        });
    }

    // Auto-render cache at boot
    if (window.migrationsData && window.migrationsData.length > 0) {
        if (typeof window.renderMigrationsTable === 'function') window.renderMigrationsTable();
        if (typeof window.renderDataMigrationsTable === 'function') window.renderDataMigrationsTable();
    }

    // Auto-load if active on page refresh
    setTimeout(() => {
        const dataMigContent = document.getElementById('dataMigrationTab');
        if (dataMigContent && !dataMigContent.classList.contains('hidden')) {
            window.loadMigrationsLazy(1, false);
        }
    }, 350);
});