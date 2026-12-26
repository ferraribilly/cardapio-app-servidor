# Cardápio App — servidor (cardápio claro estilo app + caixa + estoque + entregador)

Cardápio digital com a **interface clara/laranja estilo app** (capa, logo/avatar
redonda, navegação inferior **Início / Pedidos / Sacola / Promoções / Perfil**),
caixa PDV, estoque, entregador com código e mapa, notinha térmica e pagamentos
no padrão do **Bar do Zé**: Pix direto separado do Mercado Pago, login do dono,
lista de compra do fornecedor e relatório de vendas para imprimir.

Fluxo: cliente abre `/cardapio` → monta a sacola → finaliza (balcão, retirada
ou entrega) → o pedido cai no `/caixa` → pagamento confirmado baixa o estoque.

## Como rodar

```bash
cd cardapio-app-servidor
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

- Cardápio do cliente: http://127.0.0.1:5000/cardapio (a raiz `/` vai pra cá;
  é este o link do QR Code)
- Caixa (dono): http://127.0.0.1:5000/caixa · estoque: `/estoque`
- Entregador: http://127.0.0.1:5000/entregador

Sem `MONGO_URI` no `.env`, sobe em **modo demonstração** (memória; produtos
e pedidos somem ao reiniciar, mas o **registro do dono/empresa** fica em
`dados_locais.json` ao lado do app e sobrevive a reiniciar — não compartilhe
esse arquivo, ele tem o hash da senha). Com MongoDB de verdade, copie `.env.example` para `.env`
e preencha `MONGO_URI` (local ou Atlas). Coleções: `produtos`, `pedidos`,
`entregadores`, `contadores`, `config` (loja, Pix, Mercado Pago e a
senha/sessões do dono — só hash) e `compras_estoque`.

Popular o estoque inicial (não sobrescreve nada):

```bash
python seed.py        # 20 unidades de cada lanche e bebida
python seed.py 50     # ou a quantidade que quiser
```

## Login do dono/caixa

No **primeiro acesso** ao `/caixa` (banco ainda vazio), o dono cadastra a
empresa, cria a senha (mínimo 6 caracteres) e já entra. A mesma tela tem a
alternância **📝 Criar registro / 🔓 Já tenho registro**: quem já fez o
registro entra pela senha do dono, sem criar outro. Depois de criado, ao
recarregar/reiniciar o servidor a tela é direto a de **entrar** (o registro
fica no MongoDB — ou, sem Mongo, em `dados_locais.json`, copiado pro Mongo
quando o `MONGO_URI` for configurado, sem sobrescrever dono existente).
Se o `MONGO_URI` estiver preenchido mas o banco inacessível, o sistema
**não cria registro em memória** (ele se perderia): avisa na tela pra
conferir o `MONGO_URI` e recarregar. Crie **logo depois de instalar**, antes
de divulgar o endereço: quem abrir primeiro é quem cria a senha. A senha
fica só com hash PBKDF2; a sessão dura 30 dias no aparelho. **Sair** fica no
topo do caixa e **trocar senha** fica na aba ⚙️ Ajustes (trocar derruba os
outros aparelhos).

Esqueceu a senha? Defina a variável de ambiente `DONO_SENHA_REDEFINIR` com uma
senha nova (no `.env` ou no painel da hospedagem), reinicie o serviço, entre,
troque a senha nos Ajustes e **apague a variável**.

Sem login, as telas e APIs do dono/caixa/estoque respondem **401** sem vazar
nada. O cardápio do cliente fica aberto e o entregador continua com o código
de entrega do cliente.

## Estoque (unidades, caixa/fardo, reserva e baixa)

- Cada produto tem quantidade em **unidades**, **unidades por caixa/fardo**
  configurável (ex.: lata caixa com 12, refri 2 L fardo com 6), embalagem,
  **estoque mínimo** (alerta), **meta** (0 = automática: mínimo + 1 caixa),
  **fornecedor** e WhatsApp do fornecedor, custo/lucro (só internos) e foto.
- **Entrar caixa(s)**: 2 caixas de 12 viram +24 unidades. Também tem entrada/
  saída manual em unidades e correção de contagem.
- Pedido **aguardando pagamento reserva** o estoque (o disponível cai, sem
  baixar). **Zerado = esgotado**: não vende no cardápio.
- A **baixa é uma vez só, na venda paga** (Pix confirmado, webhook do Mercado
  Pago ou confirmação no caixa/entrega). **Cancelar antes de entregar**
  devolve o que baixou (ou só libera a reserva de quem não tinha pago).

## Lista de compra do fornecedor

A aba **Estoque** é igual à tela do dono do **Bar do Zé**: título
"📦 Estoque — abastecer por caixa", botão grande **"🛒 Lista de compra"** e um
**cartão por produto** (foto, selo ❌ ESGOTADO / ⚠️ ESTOQUE BAIXO, quantidade
grande em unidades e caixas aproximadas), com os blocos **"Quantas caixas
entraram?" / "Unidades por caixa" / "📦 Entrar caixa(s)"** e **"Unidades
avulsas (+ entra / − sai)" / "Somar / tirar unidades" / "✏️ Corrigir
contagem" / "⚙️ Mínimo, meta e fornecedor"** no próprio cartão — sem tabela
e sem janelinha de prompt. Custo/lucro continuam no cartão e no resumo, e o
formulário de adicionar/editar produto fica logo abaixo da lista.

A **"🛒 Lista de compra"** também é a do Bar do Zé: título com a data, escolha
do fornecedor, grupo verde por fornecedor com **"Comprar X caixa(s)"** em
destaque, **"Caixas que chegaram"** por item e os botões **Copiar lista /
WhatsApp do fornecedor / Imprimir lista / Baixar PDF / Baixar texto** e o
botão grande **"✅ Chegou a compra: dar entrada no estoque"** por fornecedor
(apertar duas vezes não duplica).

## Pagamentos — Pix direto (verde) x Mercado Pago (azul), separados

Na aba **⚙️ Ajustes** do caixa (igual à do Bar do Zé) são dois blocos grandes
separados, um embaixo do outro: **salvar um não apaga o outro**. Embaixo fica
o bloco vermelho **🔒 Senha do dono**.

### 💚 Pix direto na chave do dono (sem taxa)

Preencha chave, nome (como está no banco) e cidade e salve. No cardápio, o
cliente que escolher Pix recebe **QR Code + copia e cola com o valor certinho**
e um **código anti-calote** de 6 letras/números. Ele paga no banco dele e
apresenta a tela (selo **🟡 AGUARDANDO PIX — NÃO ENTREGAR**; cartão aguardando
mostra **🟡 AGUARDANDO CARTÃO — NÃO ENTREGAR**). O dono **vê o dinheiro na
conta**, confere valor/nome/código no pedido e aperta **"Recebi o Pix"**
(digita o código + confirma que viu na conta). Aí o selo vira **🟢 PAGO** e o
estoque baixa e o selo vira **🟢 PAGO NO PIX** (cartão: **🟢 PAGO NO
CARTÃO**). **Print não é pagamento.** Sem chave salva, o Pix continua pago
no caixa/retirada/entrega, como antes.

### 💙 Mercado Pago (cartão com taxa incluída)

Ative, cole o Access Token (fica só no servidor, mascarado na tela), escolha
métodos (Pix/crédito/débito/boleto), parcelas e as **taxas** (débito, crédito
1x e extra por parcela — confira na sua conta, elas variam). No cardápio o
cliente escolhe crédito/débito/Pix/boleto e as parcelas; no **cartão a taxa
entra no valor do cliente** (gross-up, mostrada na sacola antes de pagar) para
o dono receber o valor do pedido cheio. Tem botão **Testar credencial** (sem
cobrar) e os endereços de **webhook** e **retorno** para copiar.

Para confirmação automática, o sistema precisa de **URL pública HTTPS**
(preencha em "URL pública"): o Mercado Pago avisa em `/webhook/mercadopago` e
o pedido vira PAGO sozinho. Sem HTTPS, confira no app do Mercado Pago e
confirme no pedido ("Vi no Mercado Pago: pago").

Pix, cartão e dinheiro **no caixa/retirada/entrega** continuam existindo:
confirmar o pagamento no pedido (ou finalizar/entregar) marca PAGO e baixa o
estoque.

## Vendas — imprimir relatório

Na aba **Pedidos**, no bloco verde **🧾 Vendas da loja** (igual ao Bar do Zé):
escolha o período De/Até (sem mexer, é hoje) e aperte o botão grande
**🖨️ Imprimir vendas** ou **⬇️ Baixar PDF das vendas** (PDF do servidor). Só venda
**paga** entra no total, com **Pix, cartão e dinheiro separados** (e as taxas
do cartão pagas pelos clientes); **canceladas** aparecem separadas, fora do
total. A **notinha térmica** de cada pedido continua na fila de impressão.

## Meus pedidos (histórico no aparelho)

Em **Pedidos**, o cliente acompanha o status (atualiza sozinho), vê o selo
AGUARDANDO/PAGO, o QR/código do Pix e o mapa do entregador. O histórico fica
**só no aparelho** (localStorage, últimos 20 pedidos — sem banco de histórico
antigo), com **Pedir de novo** (monta a sacola com o **preço atual**, pulando
item esgotado) e **Limpar histórico**.

## Entregador

O entregador se cadastra em `/entregador` (nome, telefone, veículo, placa,
foto), pega o pedido pelo número, marca que saiu (o cliente vê no mapa) e só
confirma a entrega com o **código de 4 dígitos do cliente**. Pedido com
pagamento online ainda aguardando não entrega até o caixa confirmar.

## Cadastro da empresa / CNPJ (ReceitaWS)

O cadastro da empresa fica **no começo: na tela de primeiro acesso** (onde o
dono cria a senha, ao abrir o `/caixa` sem senha ainda). É opcional: digite o
**CNPJ** e aperte **🔎 Buscar CNPJ** — razão social, nome fantasia, endereço,
cidade e UF preenchem sozinhos, com um resuminho discreto (situação,
Simples/SIMEI, atividade principal). Tudo continua **editável à mão e o manual
manda**: a busca só preenche a tela, **nada salva sozinho** — o cadastro é
guardado junto quando ele aperta **✅ Criar senha, salvar cadastro e entrar**.
Se a ReceitaWS falhar (limite, cota, não encontrado), ele preenche à mão ou
deixa em branco: **a criação da senha não trava**. Fica guardado na config da
loja (`config/loja`: `cnpj`, `razao_social`, `nome_fantasia`, `endereco`,
`cep`, `uf`, `municipio`, `situacao_cadastral`, `simples_optante`,
`simei_optante`, `atividade_principal`, `cnpj_ultima_atualizacao`) e **não
aparece no cardápio do cliente** nem no painel Loja do caixa. A consulta só é
liberada antes de existir a senha do dono (depois, só com login), valida os
14 dígitos + dígito verificador, tem cache de 24h e timeout.

Token (opcional): sem `RECEITAWS_TOKEN` usa a API pública da ReceitaWS
(só cache, até 3 consultas/min). Com token comercial, usa
`/v1/cnpj/<cnpj>/days/30` com `Authorization: Bearer`. O token vai **só na
variável de ambiente** `RECEITAWS_TOKEN` — no Render: serviço → **Environment**
→ **Add Environment Variable** → chave `RECEITAWS_TOKEN`, valor = seu token →
salvar (o serviço reinicia). Nunca coloque o token no código, no zip ou no
GitHub.

## Produção (checklist rápido)

1. MongoDB de verdade (`MONGO_URI`) e hospedagem com **HTTPS**.
2. No primeiro acesso ao `/caixa`: cadastrar a empresa (CNPJ, opcional) e criar a senha do dono.
3. Pix direto: chave/nome/cidade nos Ajustes; fazer um Pix pequeno de teste.
4. Mercado Pago: credencial de produção, URL pública HTTPS, webhook
   cadastrado, taxas conferidas e uma compra pequena de teste.
5. Rodar `python seed.py`, ajustar preços/custos/estoque/fornecedores e
   abrir a loja no caixa.

## Nota fiscal de entrada (XML NF-e / PDF DANFE)

Na aba **Estoque**, botão discreto **“📄 Nota de entrada (XML/PDF)”**
(só dono logado; o painel abre só ao apertar, sem mudar a estrutura do
estoque):
envie o **XML da NF-e** ou o **PDF do DANFE** (máx. 8 MB). O sistema lê
fornecedor, chave, número, data e itens (nome, código/EAN, NCM, quantidade,
unidade, custo e total) e mostra a **conferência** — nada entra sem confirmar.
Na conferência dá pra editar nome, categoria (produto novo), quantidade,
custo e **preço de venda** (sem margem inventada: produto novo exige o preço
do dono), casar com produto existente (sugestão por EAN/código/nome) ou criar
novo, desmarcar item e adicionar item na mão. Ao confirmar: **soma no
estoque, atualiza o custo**, guarda a compra (`compras_estoque`) e a nota com
o arquivo original (`notas_entrada`, arquivo em base64 no banco, igual às
fotos dos produtos — nenhuma credencial nova). Nota repetida (mesma chave ou
mesmo arquivo) avisa e só lança de novo com confirmação. Produto que ficou
**sem imagem** pede a foto de cada um logo depois (mesmo envio/redução das
outras fotos, jpg/png/webp); dá pra **pular** e colocar depois em “Editar
produto” — sem foto, o cardápio usa a imagem padrão.

Limites: o **XML lê certinho**; o **PDF é tentativa** (texto do DANFE via
`pypdf`, com leitura simples de reserva) — DANFE escaneado/foto não tem texto
e os itens podem não ser reconhecidos conforme o layout; nesses casos a
conferência marca “precisa conferência” e os itens entram na mão, ou envie o
XML. Quantidade fracionada (ex.: kg) precisa virar **unidades inteiras** na
conferência, porque o estoque é em unidades.

## Notificações push pro dono (pedido novo / pagamento aprovado)

No topo do **caixa** tem o botão discreto **🔔 Ativar notificações**. O dono
aperta, o navegador pede a permissão **só nessa hora** e o aparelho passa a
receber aviso mesmo com o caixa fechado: **pedido novo** (valor, mesa/entrega/
retirada/balcão e forma de pagamento) e **pagamento aprovado pelo Mercado
Pago** (webhook, só na virada pra aprovado; confirmação manual no caixa não
avisa, porque foi o próprio dono). Tocar no aviso abre/foca os pedidos em
`/caixa`. Apertar de novo no mesmo aparelho **desativa**; cada aparelho ativa
separado. Assinatura vencida/removida (erro 404/410 do serviço de push) é
apagada do banco sozinha (`push_subscriptions`, ligada ao dono/loja).

Configuração (uma vez, no servidor — as chaves vão **só** em variável de
ambiente, nunca no código/zip/GitHub):

1. Gere o par de chaves fora do servidor: `npx --yes web-push generate-vapid-keys`
2. No Render: serviço → **Environment** → **Add Environment Variable**, três vezes:
   `VAPID_PUBLIC_KEY` (Public Key), `VAPID_PRIVATE_KEY` (Private Key) e
   `VAPID_SUBJECT` = `mailto:seu@email`. Salve (o serviço reinicia) e confira
   que `pywebpush` instalou pelo `requirements.txt`.
3. Abra o `/caixa` em **HTTPS**, aperte **🔔 Ativar notificações** e aceite a
   permissão. Faça um pedido de teste pelo cardápio pra conferir o aviso.

Sem as chaves, o botão mostra **🔔 Falta configurar** e avisa ao apertar; o
resto do sistema (pedido, caixa, estoque, pagamentos) funciona igual.

Limites honestos: precisa de **HTTPS** (localhost serve só pra teste no
computador); a permissão é **por aparelho/navegador** — trocou de celular ou
limpou o navegador, ativa de novo; no **iPhone** só funciona com o caixa
**instalado na Tela de Início** (Compartilhar → Adicionar à Tela de Início,
iOS 16.4+) e aberto pelo ícone; **som e vibração** são do aparelho (modo
silencioso/não perturbe pode segurar o aviso) e a entrega é do serviço de
push do navegador, que pode atrasar alguns segundos.

## Integração iFood

Aba discreta **iFood** no painel do dono (`/dono/ifood`), sem mudar as
telas existentes:

- **Conectar**: códigozinho de vínculo (o dono autoriza no Portal do
  Parceiro, sem entregar senha), escolha da loja, refresh automático do
  token e desconectar. `IFOOD_CLIENT_ID`/`IFOOD_CLIENT_SECRET` só por
  variável de ambiente; tokens só no servidor/banco.
- **Produtos**: traz catálogo/categorias/foto/preço/adicionais com
  conferência editável (estoque, custo, preço de venda, marcar/desmarcar,
  casar com produto existente) e cria/atualiza produto + estoque sem
  duplicar. Catálogo avançado: preço/status/código PDV, quantidade
  máxima vendável, itens vendáveis/bloqueados, versão.
- **Pedidos**: eventos a cada 30s com ACK depois de processar, detalhe,
  confirmar/preparando/pronto/despachar/cancelar com motivo, rastreio,
  baixa de estoque uma vez só por código PDV, devolução no cancelamento
  e push pro dono em pedido novo.
- **Loja**: status, pausas, horários, tempo de preparo, QR de check-in.
- **Financeiro**: vendas, repasse, pagamentos, ocorrências, recebíveis,
  benefícios e arquivo de conciliação do mês.
- **Avaliações** (listar/resumo/responder), **Promoções**, **Analytics**
  D-1, **entregador iFood** (Shipping), **logística** do entregador
  próprio, **picking** e **item de mercado** (só com módulo liberado).

Sem credencial ou sem homologação de um módulo, a tela mostra aviso
claro e o resto do cardápio continua funcionando. Produção exige
homologação da aplicação em cada módulo no iFood Developer.
