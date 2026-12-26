/* Cardápio App — service worker mínimo do caixa (só notificações push).
   Sem cache de páginas: o caixa sempre busca a versão atual no servidor,
   igual antes. Este arquivo só recebe o push, mostra o aviso e, ao tocar,
   abre/foca o painel de pedidos (/caixa). */
self.addEventListener("install", function (event) {
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", function (event) {
  var dados = {};
  try {
    dados = event.data ? event.data.json() : {};
  } catch (e) {
    dados = { body: event.data ? event.data.text() : "" };
  }
  var titulo = dados.title || "🧾 Pedido novo";
  var opcoes = {
    body: dados.body || "Você tem um pedido novo no caixa.",
    icon: dados.icon || "/static/img/icon-192.png",
    badge: "/static/img/icon-192.png",
    tag: dados.tag || "cardapio-app",
    renotify: true,
    vibrate: [200, 100, 200],
    data: { url: dados.url || "/caixa" }
  };
  event.waitUntil(self.registration.showNotification(titulo, opcoes));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var destino = (event.notification.data && event.notification.data.url) || "/caixa";
  if (destino.charAt(0) !== "/") destino = "/caixa";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true })
      .then(function (janelas) {
        for (var i = 0; i < janelas.length; i++) {
          var janela = janelas[i];
          try {
            var caminho = new URL(janela.url).pathname;
            if ((caminho === "/caixa" || caminho === "/estoque") && "focus" in janela) {
              if ("navigate" in janela && caminho !== destino) janela.navigate(destino);
              return janela.focus();
            }
          } catch (e) { /* segue procurando */ }
        }
        if (self.clients.openWindow) return self.clients.openWindow(destino);
      })
  );
});

/* Se o navegador trocar a assinatura (ex.: reinstalou), tenta assinar de
   novo com a mesma chave e avisar o servidor (cookie do dono vai junto). */
self.addEventListener("pushsubscriptionchange", function (event) {
  var opcoes = (event.oldSubscription && event.oldSubscription.options) || null;
  if (!opcoes) return;
  event.waitUntil(
    self.registration.pushManager.subscribe(opcoes)
      .then(function (assinatura) {
        return fetch("/api/push/assinar", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({ subscription: assinatura.toJSON() })
        });
      })
      .catch(function () { /* o dono ativa de novo pelo botão do caixa */ })
  );
});
