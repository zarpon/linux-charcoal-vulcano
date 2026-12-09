# Ferramentas NAP e persistência do aprendizado

Cada build consulta o HEAD atual de `firelzrd/nap`, branch `main`, e busca
as ferramentas de `tools/` nesse commit. A busca ocorre também nos builds locais
normais, mesmo se uma execução anterior deixou arquivos no diretório de build.
Commit, SHA-256 originais e hashes dos arquivos adaptados ficam registrados em
`logs/nap-tools-upstream.json` e no `UPSTREAM.json` instalado com o pacote.

A integração de serviços e as correções de persistência são reaplicadas por
`git apply --check`, sem fuzz. Uma falha de download, uma mudança incompatível
ou arquivos modificados depois da busca interrompem o build, sem publicar uma
cópia antiga como alternativa. Novos arquivos auxiliares upstream também são
incluídos em `/usr/lib/nap/tools`, preservando imports relativos do `napctl`.

O NAP já aprende dentro do governador de CPU idle. Esta integração preserva os
pesos aprendidos entre reinicializações e acrescenta comandos de diagnóstico e
um visualizador. Ela não acrescenta treinamento em segundo plano e não permite
concluir que haverá aumento de FPS sem medir os jogos no hardware de destino.


## NAP 0.7 e retorno ao kernel anterior

O NAP 0.7 mudou o modelo e deixou de expor os pesos no sysfs.
No código 0.7.0 validado, o Charcoal acrescenta `/dev/nap-model-state`,
acessível apenas a administradores. O `napctl` salva os coeficientes da correção
neural e linear por CPU, não o plano de ociosidade em andamento nem a calibração.
A restauração é enfileirada na CPU e aplicada quando ela planeja o próximo
período de ociosidade.

O serviço salva em `/var/lib/nap/state-v7` e conserva a cópia
`state-v7.prev`. Um arquivo corrompido, grande demais ou de outra máquina
não substitui o backup compatível. Os arquivos legados `state` e `state.prev`
não são convertidos, sobrescritos nem removidos. Ao reiniciar com o kernel
anterior, a ferramenta volta a usar o caminho antigo no sysfs.

O visualizador 0.7 mostra os multiplicadores de correção, comparando o
modelo salvo com o modelo inicial do kernel. Isso não representa a decisão
final do governador. Para arquivos antigos, use o visualizador legado do pacote 0.7 em `/usr/share/nap/napviz-legacy.html`.

## Instalação automática

O pacote do kernel Charcoal para SteamOS instala:

- `/usr/bin/napctl`: exportar, importar, inspecionar, salvar, restaurar e calcular
  a média dos pesos;
- `nap-state.service`: restaura no boot e salva no desligamento;
- `nap-state-save.service` e `nap-state-save.timer`: salvam a cada 30 minutos;
- `/usr/share/nap/napviz.html`: visualizador local, sem servidor;
- `/usr/share/nap/napviz/`: fontes e ferramentas para reconstruir/verificar o
  visualizador.

Os serviços e o timer são habilitados na instalação e nos upgrades. Com as
ferramentas 0.7, as unidades reconhecem
`/dev/nap-model-state` ou o caminho legado
`/sys/devices/system/cpu/nap/weights`. O pacote legado continua exigindo o
caminho no sysfs. Sem uma interface compatível, as unidades não executam.
O build verifica a compatibilidade entre a interface do kernel e as ferramentas.
No empacotamento Charcoal, as fixtures offline servem apenas aos testes.

No SteamOS, os arquivos ficam no diretório persistente `/var/lib/nap`, com modo `0700` e arquivos `0600`.
As gravações usam arquivo temporário, sincronização e troca atômica. Um lock
serializa as operações automáticas e manuais, inclusive o seletor legado
`weights_cpu`.

Antes de importar, todos os registros, dimensões, checksums e valores dos pesos
são validados. Estado de outra CPU/tabela de idle é ignorado, e o kernel rejeita
mudanças incompatíveis de formato ou modelo. Estado inválido tenta o snapshot
anterior; sem um snapshot utilizável, permanece o modelo padrão do kernel.
Upgrades não reiniciam o serviço para carregar um snapshot mais antigo sobre o
aprendizado atual. Remover o pacote para o timer, salva o estado e desabilita as
unidades, preservando os arquivos de aprendizado.

A integração não altera a seleção do governador, seus parâmetros de aprendizado,
sysctl, LRU CAST ou a política de swap existente.

## Verificação após reiniciar

```bash
cat /sys/devices/system/cpu/cpuidle/current_governor
cat /sys/devices/system/cpu/nap/version
systemctl status nap-state.service nap-state-save.timer --no-pager
systemctl list-timers nap-state-save.timer
sudo napctl save
if test -c /dev/nap-model-state; then
    sudo napctl info /var/lib/nap/state-v7
else
    sudo napctl info /var/lib/nap/state
fi
```

`active (exited)` é normal para o serviço de restauração. O timer deve estar
ativo. Se nenhuma CPU ainda inicializou seu modelo, `napctl save` informa que
não há aprendizado para salvar e conserva os snapshots existentes. No NAP
0.7, a mensagem de restauração confirma apenas o enfileiramento. Se algum
modelo ainda estiver na fila, a exportação pede para tentar novamente após a
CPU entrar em ociosidade. Em uma máquina de teste, confirme que o governador
ativo é `nap` e confira a restauração depois de um novo boot e de um período
ocioso; só o status do serviço não comprova que o modelo foi aplicado.

Para visualizar, abra `/usr/share/nap/napviz.html` no navegador. Exporte um
snapshot para um arquivo que seu usuário possa ler e arraste-o para a página:

```bash
sudo napctl export /tmp/nap-state
sudo chown "$(id -un):$(id -gn)" /tmp/nap-state
```

Para interromper a persistência automática:

```bash
sudo systemctl disable --now nap-state-save.timer nap-state.service
```

## Atualizar as fontes do pacote Arch

`nap-tools/` mantém o integrador, a adaptação revisada `integration.patch` e
as fixtures para testes sem rede. `nap-tools.tar.gz` é um snapshot reproduzível
desse bootstrap, validado por SHA-256. Ele não é usado como versão das ferramentas
nos pacotes de produção: `prepare()` busca o upstream atual em
`src/nap-tools-latest`, valida os arquivos e empacota esse resultado.

Após alterar o integrador ou suas fixtures, regenere o bootstrap com
`python3 nap-tools/make-archive.py` e atualize sua entrada em `PKGBUILD`.
Para verificar uma busca separadamente:

```bash
python3 nap-tools/refresh-tools.py --output .resolved-nap-tools --record logs/nap-tools-upstream.json
NAP_TOOLS_TEST_SOURCE_DIR="$PWD/.resolved-nap-tools" python3 tests/test_nap_tools.py
```

A instalação do kernel continua habilitando os serviços automaticamente.
A busca de versões ocorre no build; o Deck recebe as ferramentas dentro do
pacote e não precisa baixar código no boot.
