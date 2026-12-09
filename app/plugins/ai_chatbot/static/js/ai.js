window.toggleChatBubble = function() {
    const chatWindow = document.getElementById('ai-chat-window');
    if (chatWindow) {
        if (chatWindow.classList.contains('hidden')) {
            // Remove a classe hidden e força um reflow para a animação disparar
            chatWindow.classList.remove('hidden');
            // Pequeno timeout para dar tempo do browser processar a remoção do 'hidden'
            setTimeout(() => {
                chatWindow.classList.remove('scale-95', 'opacity-0');
                chatWindow.classList.add('scale-100', 'opacity-100');
                document.getElementById('ai-chat-input')?.focus();
            }, 10);
        } else {
            // Inicia a animação de fechar
            chatWindow.classList.remove('scale-100', 'opacity-100');
            chatWindow.classList.add('scale-95', 'opacity-0');
            // Aguarda o tempo da transição do Tailwind (300ms) antes de ocultar com 'hidden'
            setTimeout(() => {
                chatWindow.classList.add('hidden');
            }, 300);
        }
    }
};

window.toggleChatExpand = function() {
    const chatWindow = document.getElementById('ai-chat-window');
    const expandIcon = document.getElementById('ai-expand-icon');
    const shrinkIcon = document.getElementById('ai-shrink-icon');
    if (!chatWindow) return;

    const isExpanded = chatWindow.classList.toggle('ai-chat-expanded');
    if (isExpanded) {
        chatWindow.classList.remove('sm:w-[460px]', 'md:w-[500px]', 'h-[540px]');
        chatWindow.classList.add('w-[94vw]', 'sm:w-[700px]', 'md:w-[840px]', 'h-[82vh]');
        if (expandIcon) expandIcon.classList.add('hidden');
        if (shrinkIcon) shrinkIcon.classList.remove('hidden');
    } else {
        chatWindow.classList.remove('w-[94vw]', 'sm:w-[700px]', 'md:w-[840px]', 'h-[82vh]');
        chatWindow.classList.add('sm:w-[460px]', 'md:w-[500px]', 'h-[540px]');
        if (expandIcon) expandIcon.classList.remove('hidden');
        if (shrinkIcon) shrinkIcon.classList.add('hidden');
    }
    localStorage.setItem('sysbkp_ai_chat_expanded', isExpanded ? '1' : '0');
};

document.addEventListener('DOMContentLoaded', () => {
    const chatForm = document.getElementById('ai-chat-form');
    const chatInput = document.getElementById('ai-chat-input');
    const chatMessages = document.getElementById('ai-chat-messages');

    function appendMessage(text, isUser = false) {
        // Limpa a mensagem inicial estática caso ela exista no HTML puro
        if (chatMessages.children.length === 1 && chatMessages.querySelector('.bg-gray-700')) {
            // Se for o primeiro append dinâmico, opcionalmente limpa o mock do HTML
            const mockMessage = chatMessages.querySelector('.max-w-\\[85\\%\\]')?.parentElement;
            if (mockMessage && !mockMessage.id) mockMessage.remove();
        }

        const div = document.createElement('div');
        // Alinha à direita se for usuário, à esquerda se for a IA
        div.className = `flex w-full ${isUser ? 'justify-end' : 'justify-start'}`;
        
        const bubble = document.createElement('div');
        // Adiciona cantos inteligentes (rounded-tr-none para o usuário, rounded-tl-none para a IA)
        bubble.className = `p-3 max-w-[85%] shadow-sm text-sm transition-all duration-200 ${
            isUser 
                ? 'bg-teal-600 text-white rounded-xl rounded-tr-none' 
                : 'bg-gray-700 border border-gray-600/50 text-gray-200 rounded-xl rounded-tl-none'
        }`;
        
        if (isUser) {
            bubble.textContent = text;
        } else {
            bubble.innerHTML = window.simpleMarkdown ? window.simpleMarkdown(text, true) : text.replace(/\n/g, '<br>');
        }
        
        div.appendChild(bubble);
        chatMessages.appendChild(div);
        chatMessages.scrollTop = chatMessages.scrollHeight;
    }

    // Mensagem de boas vindas inicial dinâmica
    chatMessages.innerHTML = ''; // Limpa qualquer lixo ou mock do HTML
    appendMessage("Olá! Sou o assistente virtual de Banco de Dados. Em que posso te ajudar hoje?", false);

    // Restaura preferência de tamanho expandido se salvo
    if (localStorage.getItem('sysbkp_ai_chat_expanded') === '1') {
        window.toggleChatExpand();
    }

    if (chatForm) {
        chatForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const message = chatInput.value.trim();
            if (!message) return;

            appendMessage(message, true);
            chatInput.value = '';
            chatInput.disabled = true;

            const loadingDiv = document.createElement('div');
            loadingDiv.className = 'flex justify-start w-full';
            loadingDiv.id = 'ai-typing-indicator';
            loadingDiv.innerHTML = `
                <div class="bg-gray-700/50 border border-gray-600/30 text-gray-400 text-xs italic p-2 rounded-xl rounded-tl-none animate-pulse">
                    Pensando...
                </div>
            `;
            chatMessages.appendChild(loadingDiv);
            chatMessages.scrollTop = chatMessages.scrollHeight;

            try {
                // CORREÇÃO: Alterado de 'response' para 'aiResponse' para não colidir com o escopo externo
                const aiResponse = await fetch('/ai/api/chat_command', { 
                    method: 'POST', 
                    headers: { 'Content-Type': 'application/json' }, 
                    body: JSON.stringify({ message }) 
                });
                const data = await aiResponse.json();
                document.getElementById('ai-typing-indicator')?.remove();
                appendMessage(data.message || "Desculpe, não consegui processar a resposta.");
            } catch (err) {
                document.getElementById('ai-typing-indicator')?.remove();
                appendMessage("Erro de comunicação com o servidor de IA.");
            } finally {
                chatInput.disabled = false;
                chatInput.focus();
            }
        });
    }

    // --- HOOKS: A IA "ESCUTA" EVENTOS DA BASE DE FORMA CEGA ---
    document.addEventListener('app:logUpdated', (e) => {
        const { message, isError } = e.detail;
        if (isError) console.log(`[AI Plugin Observer] Erro detectado no Console Global: ${message}`);
    });
    document.addEventListener('app:backupStarted', (e) => console.log(`[AI Plugin Observer] Backup iniciado`, e.detail));
    document.addEventListener('app:migrationStarted', (e) => console.log(`[AI Plugin Observer] Migração iniciada`, e.detail));
    document.addEventListener('app:tabChanged', (e) => console.log(`[AI Plugin Observer] Usuário mudou para aba: ${e.detail.tabId}`));
});