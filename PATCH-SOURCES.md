# Política de fontes e compatibilidade

A entrada `automation/prepare-steamos-stable.py` consulta o canal stable oficial da Valve, identifica o kernel na lista de pacotes da imagem e deriva o índice de fontes pela versão do SteamOS. SteamOS 3.9 usa `jupiter-3.9`; 3.10 usa automaticamente `jupiter-3.10`. Não escolhemos uma série só por ela aparecer em main ou no índice de fontes.

`automation/patch-sources.json` declara todas as famílias de patches. A política gerada em `logs/patch-source-overrides-stable.json` utiliza a série detectada, preservando as famílias, os portes e os hashes de origem. Os nomes históricos de alguns helpers mantêm `7.2`, sem fixar a descoberta do stable nessa versão.

O resolvedor identifica primeiro a versão mais recente de cada projeto upstream. Prefere a variante nativa dessa versão para a série detectada. Quando precisa de um porte local, exige versão/hash upstream exatos; mudança desses bytes interrompe o build para revisão. Adaptadores validam a estrutura esperada e a preparação confere a aplicação contra a árvore real antes da compilação. Uma nova série pode exigir correção dos portes; não removemos patches para concluir um build.

Essa prioridade inclui revisões `rN`: a variante nativa só vence quando pertence à versão upstream mais recente; se houver uma versão posterior exclusiva de outra série, utiliza-se o porte revisado dessa versão. O CAST vem de `firelzrd/lru_cast`, com `CONFIG_LRU_CAST=y` e ativação padrão do upstream. O adaptador tenta os bytes originais primeiro e só adapta o contexto de includes revisado; mudanças desconhecidas exigem revisão, sem baixar uma release anterior. Não instalamos ajuste de `vm.swappiness`: permanece o padrão do kernel, sujeito às configurações externas do sistema.

Fontes de commit único ou listas de discussão são registradas por seus bytes exatos. MBOX/MIME é decodificado antes do hash e aplicação. A série AMD P-State EPP boost mantém quatro componentes independentes. Fontes já incorporadas pela Valve são contabilizadas pelo resolvedor, sem duplicação funcional.

A correção libbpf de `elf.c` acompanha a revisão v4 incorporada em `torvalds/linux@fab45b962749184e1a1a57c7c583782b78fad539`. A preparação autentica o patch e verifica as duas inicializações no início de `elf_open()`, antes de qualquer saída de erro. Quando já incorporadas, mantém o arquivo byte a byte e registra `already-integrated`, commit do kernel e SHA256 no lock. Quando ausentes, aplica a v4 com verificação estrita e valida o resultado. A antiga v2 apenas suprimia o aviso GCC e foi substituída por essas inicializações; sua permanência em uma lista downstream não comprova uma correção adicional.

`logs/patch-lock.json` registra versões, commits, caminhos, URLs, origens, SHA-256 e tamanho de componentes principais e auxiliares. `logs/steamos-stable-source.json` registra a imagem stable e a fonte exata. O build valida ambos antes de publicar a Latest.

Patches locais Van Gogh e IOMMU permanecem versionados. O antigo overlay BORE 6.16 é preservado como referência de compatibilidade; não substitui a seleção do BORE upstream atual. As implementações 6.18 substituídas foram removidas da árvore corrente e continuam recuperáveis no histórico Git.
