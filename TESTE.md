# Teste do bot — sem dinheiro real

Faça estes testes antes de mostrar o bot aos clientes. Use valores
pequenos de teste (ex.: 0,01 USDT) e nunca pague valores reais nestes testes.

## Antes de começar
- [ ] `python bot.py` sem `BOT_TOKEN` mostra a mensagem em PT-BR
      `❌ Falta o BOT_TOKEN.` e sai sem erro estranho.
- [ ] Com o token e o `ADMIN_TELEGRAM_ID` definidos, o bot arranca e
      mostra `✅ Kroma'store MARKET! a arrancar... (polling)`.

## Cliente
- [ ] `/start` mostra o menu: Perfil, Produtos, Carteira, Ajuda,
      Meus pedidos, Meus depósitos.
- [ ] **Perfil** mostra o saldo (0 USDT no início).
- [ ] **Ajuda** mostra as dúvidas: como depositar, código de depósito,
      pagamentos aceites, saldo pré-pago.
- [ ] Perguntar uma coisa fora do FAQ (ex.: “vocês vendem geladeira?”)
      responde que vai passar ao suporte — e o admin recebe a mensagem.
      O bot nunca inventa preço ou prazo.

## Admin — produtos
- [ ] `/admin` só funciona para o `ADMIN_TELEGRAM_ID`. Noutra conta,
      responde que não tem acesso.
- [ ] `/adicionarproduto` pede, por ordem: nome, descrição, preço,
      categoria, emoji, foto (envie uma imagem ou escreva `pular`),
      e o que o cliente recebe.
- [ ] O produto aparece em **Produtos** → categoria, com foto, nome,
      descrição e preço certos.
- [ ] `/editarpreco <id> <novo preço>` muda o preço.
- [ ] Excluir um produto em **/admin → Ver produtos** tira-o da loja.

## Depósito — código (fluxo antigo, sem dinheiro real)
- [ ] Admin: `/gerarcodigo 1` gera um código de 14 caracteres.
- [ ] Cliente: **Carteira → Resgatar código**, envia o código.
      O saldo fica 1 USDT e o código não pode ser usado duas vezes.
- [ ] Enviar um código errado responde “código não encontrado”.

## Depósito — valor único (sem pagar de verdade)
- [ ] Cliente: **Carteira → Depositar → 1 USDT**.
      O bot mostra um valor exato tipo 1,00011 USDT (centavos únicos)
      e os três pagamentos: TON, BEP-20 e FaucetPay.
- [ ] Dois depósitos de 1 USDT seguidos mostram centavos **diferentes**.
- [ ] **Meus depósitos** mostra o depósito como “Aguardando pagamento”.
- [ ] Não pague nada neste teste: o depósito fica pendente, e é isso
      que se espera. Para testar a confirmação automática, pague um
      valor muito pequeno (0,01 USDT, que vira 0,010xx USDT) e veja
      se o saldo é creditado em até 1–2 minutos.

## Compra e entrega manual
- [ ] Com saldo de teste (do código), compre o produto de teste.
      O saldo desconta e o pedido aparece em **Meus pedidos** como
      “Aguardando entrega”.
- [ ] O admin recebe a mensagem do novo pedido, com o que o cliente recebe.
- [ ] Tente comprar um produto mais caro que o saldo: o bot avisa
      “Saldo insuficiente” e manda depositar.
- [ ] Admin: `/entregar <nº do pedido>` marca como entregue e o cliente
      recebe a mensagem de entrega.

## Limpeza depois dos testes
- [ ] Apague os produtos e pedidos de teste (ou apague o `bot.db`
      e arranque o bot de novo — ele cria uma base vazia).
- [ ] Confirme que nenhum código de teste ficou por usar.
