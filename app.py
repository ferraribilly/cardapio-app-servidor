"""
Cardápio Digital — servidor Flask (caixa + controle de estoque + pedidos)

- Com MONGO_URI válido no .env: usa MongoDB (coleções produtos, pedidos, contadores).
  Se o Mongo estiver inacessível ao ligar, tenta de novo ao abrir o caixa
  (não cai em memória calado) e NÃO aceita criar o registro do dono sem
  banco — senão o registro se perderia ao reiniciar e a tela de primeiro
  acesso voltaria toda hora.
- Sem MONGO_URI: sobe em MODO DEMONSTRAÇÃO em memória para testar sem
  banco (produtos/pedidos somem ao reiniciar), mas o REGISTRO do dono
  (senha só com hash + cadastro da empresa) fica salvo em
  dados_locais.json ao lado do app, pra sobreviver a reiniciar o servidor.
  Ao configurar o MONGO_URI depois, esse registro é copiado pro Mongo
  (sem sobrescrever dono que já exista lá). No Render o disco é
  temporário: produção de verdade é com MONGO_URI.
- Pagamento separado nos Ajustes/caixa: Pix direto na chave do dono
  (bloco verde, QR/copia e cola, anti-calote com código) e Mercado Pago
  (bloco azul, Checkout Pro, cartão com taxa incluída/gross-up), além de
  Pix/cartão/dinheiro no caixa/retirada/entrega. Sem split/marketplace fee.
- Caixa/estoque protegidos por login do dono (senha criada no 1º acesso,
  só hash PBKDF2). Cardápio do cliente e entregador (código) abertos.
- Notificações push (Web Push) pro dono: botão discreto no caixa, pedido
  novo e pagamento Mercado Pago aprovado; chaves VAPID só por ambiente
  (VAPID_PUBLIC_KEY/PRIVATE_KEY/SUBJECT) — sem chave, nada quebra.
- Estoque em unidades com entrada por caixa/fardo, reserva enquanto
  aguarda pagamento, baixa uma vez na venda paga e devolução ao cancelar
  antes de entregar. Lista de compra por fornecedor e relatório de
  vendas para imprimir (A4/PDF), no padrão do Bar do Zé.
"""
import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zlib
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import (Flask, Response, jsonify, make_response, redirect,
                   render_template, request)

load_dotenv()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # nota XML/PDF: máx. 8 MB (foto segue máx. 1,5 MB)

MONGO_URI = os.environ.get("MONGO_URI", "").strip()
MONGO_DB = os.environ.get("MONGO_DB", "cardapio_digital").strip() or "cardapio_digital"

STATUS_VALIDOS = ["novo", "preparando", "pronto", "entregue", "finalizado", "cancelado"]
TIPOS_VALIDOS = ["balcao", "retirada", "entrega"]
PAGAMENTOS_VALIDOS = ["pix", "cartao", "dinheiro", "mercadopago"]
ENTREGA_STATUS = ["aguardando", "aceito", "saiu_para_entrega", "entregue", "cancelado"]


def parse_valor(valor):
    """Aceita 25, 25.5, "25,50" e "R$ 1.234,56" -> float."""
    if valor is None or valor == "":
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = str(valor).strip().replace("R$", "").replace(" ", "")
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    return float(texto)


def parse_bool(valor, padrao=True):
    if valor is None:
        return padrao
    if isinstance(valor, bool):
        return valor
    return str(valor).strip().lower() in ("1", "true", "sim", "on", "ativo")


# --------------------------------------------------------------------------
# Camada de dados: MongoDB de verdade ou memória (demonstração)
# --------------------------------------------------------------------------
class Store:
    def __init__(self):
        self.modo = "demonstracao"
        self.db = None
        self.erro_mongo = None
        self._produtos = []   # memória
        self._pedidos = []    # memória
        self._entregadores = []  # memória
        self._config_mp = None   # memória (config do Mercado Pago)
        self._config_pix = None  # memória (Pix direto, separado do MP)
        self._config_loja = None  # memória (abertura/fechamento da loja)
        self._auth = None        # memória (senha/sessões do dono)
        self._compras_estoque = {}  # memória (entradas da lista de compra)
        self._notas_entrada = []  # memória (notas fiscais de entrada)
        self._push_subs = []  # memória (assinaturas Web Push do dono)
        self._contador_pedido = 0
        # Registro do dono/empresa sem Mongo: arquivo local ao lado do app
        # (DADOS_LOCAIS_PATH muda o lugar). Nunca vai pro zip/Git: tem o
        # hash da senha e as sessões — ver .gitignore.
        self._arquivo_local = (
            os.environ.get("DADOS_LOCAIS_PATH", "").strip()
            or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "dados_locais.json"))
        self._local_lock = threading.Lock()
        self._mongo_lock = threading.Lock()
        self._ultima_tentativa_mongo = 0.0
        self._carregar_local()
        if MONGO_URI:
            self._conectar_mongo(tentativas=2)

    # ---- registro local (só dono/empresa, só sem Mongo) ----
    def _carregar_local(self):
        try:
            with open(self._arquivo_local, encoding="utf-8") as arq:
                dados = json.load(arq)
        except FileNotFoundError:
            return
        except Exception as exc:  # arquivo ilegível: avisa, NÃO apaga
            print("AVISO: não consegui ler o registro local "
                  f"({self._arquivo_local}): {exc}")
            return
        if isinstance(dados, dict):
            if isinstance(dados.get("auth_dono"), dict):
                self._auth = dados["auth_dono"]
            if isinstance(dados.get("loja"), dict):
                self._config_loja = dados["loja"]

    def _salvar_local(self):
        """Grava dono/empresa no arquivo local (escrita atômica).

        Só sem MONGO_URI: com Mongo configurado, quem manda é o banco —
        gravar aqui criaria um segundo registro divergente.
        """
        if MONGO_URI:
            return False
        with self._local_lock:
            dados = {"auth_dono": self._auth, "loja": self._config_loja}
            temporario = self._arquivo_local + ".tmp"
            try:
                with open(temporario, "w", encoding="utf-8") as arq:
                    json.dump(dados, arq, ensure_ascii=False)
                try:
                    os.chmod(temporario, 0o600)
                except OSError:
                    pass
                os.replace(temporario, self._arquivo_local)
                return True
            except Exception as exc:
                print("AVISO: não consegui salvar o registro local "
                      f"({self._arquivo_local}): {exc}")
                return False

    # ---- conexão Mongo (com nova tentativa, sem cair em memória) ----
    def _conectar_mongo(self, tentativas=1):
        from pymongo import MongoClient

        for tentativa in range(max(1, tentativas)):
            try:
                client = MongoClient(MONGO_URI,
                                     serverSelectionTimeoutMS=5000,
                                     connectTimeoutMS=5000)
                client.admin.command("ping")
                self.db = client[MONGO_DB]
                self.modo = "mongodb"
                self.erro_mongo = None
                try:
                    self.db.compras_estoque.create_index("chave", unique=True)
                except Exception:
                    pass
                try:
                    self.db.push_subscriptions.create_index(
                        "endpoint", unique=True)
                except Exception:
                    pass
                self._migrar_local_para_mongo()
                return True
            except Exception as exc:  # banco fora do ar: não derruba o app
                self.erro_mongo = str(exc)
                self.db = None
                self.modo = "demonstracao"
                if tentativa + 1 < tentativas:
                    time.sleep(1)
        self._ultima_tentativa_mongo = time.time()
        return False

    def garantir_conexao(self):
        """Mongo configurado mas fora ao ligar: tenta de novo (no máximo
        a cada 15s) em vez de ficar em memória até reiniciar o serviço —
        era isso que fazia o registro 'sumir' e voltar o primeiro acesso.
        """
        if self.db is not None or not MONGO_URI:
            return self.db is not None
        with self._mongo_lock:
            if self.db is not None:
                return True
            if time.time() - self._ultima_tentativa_mongo < 15:
                return False
            self._ultima_tentativa_mongo = time.time()
            return self._conectar_mongo(tentativas=1)

    def _migrar_local_para_mongo(self):
        """Registro criado sem Mongo entra pro banco quando ele aparece,
        sem sobrescrever dono/empresa que já existam no Mongo."""
        try:
            if (self._auth or {}).get("senha_hash") and not self.db.config.find_one(
                    {"_id": "auth_dono"}):
                self.db.config.update_one({"_id": "auth_dono"},
                                          {"$set": self._auth}, upsert=True)
                print("Registro do dono copiado do arquivo local pro MongoDB.")
            if self._config_loja and not self.db.config.find_one(
                    {"_id": "loja"}):
                self.db.config.update_one({"_id": "loja"},
                                          {"$set": self._config_loja},
                                          upsert=True)
                print("Cadastro da empresa copiado do arquivo local pro MongoDB.")
        except Exception as exc:
            print("AVISO: não consegui copiar o registro local pro Mongo:", exc)

    # ---- produtos ----
    def listar_produtos(self):
        if self.db is not None:
            return [self._doc(p) for p in self.db.produtos.find().sort([("categoria", 1), ("nome", 1)])]
        return sorted((dict(p) for p in self._produtos), key=lambda p: (p["categoria"], p["nome"]))

    def obter_produto(self, produto_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                doc = self.db.produtos.find_one({"_id": ObjectId(produto_id)})
            except InvalidId:
                doc = self.db.produtos.find_one({"_id": produto_id})
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._produtos if p["id"] == produto_id), None)

    def produto_por_nome(self, nome):
        nome_norm = (nome or "").strip().lower()
        for p in self.listar_produtos():
            if p["nome"].strip().lower() == nome_norm:
                return p
        return None

    def criar_produto(self, dados):
        agora = datetime.now(timezone.utc).isoformat()
        produto = {
            "nome": dados["nome"].strip(),
            "categoria": (dados.get("categoria") or "Geral").strip(),
            "descricao": (dados.get("descricao") or "").strip(),
            "preco": round(parse_valor(dados.get("preco")), 2),
            "custo": round(parse_valor(dados.get("custo")), 2),
            "quantidade": int(dados.get("quantidade") or 0),
            "estoque_minimo": int(dados.get("estoque_minimo") or 0),
            "estoque_meta": max(0, int(dados.get("estoque_meta") or 0)),
            "unidades_por_caixa": max(1, int(dados.get("unidades_por_caixa") or 1)),
            "embalagem": str(dados.get("embalagem") or "Unidade avulsa (sem caixa)").strip(),
            "fornecedor": str(dados.get("fornecedor") or "").strip()[:80],
            "fornecedor_whatsapp": re.sub(r"\D", "", str(dados.get("fornecedor_whatsapp") or ""))[:13],
            "codigo_fornecedor": str(dados.get("codigo_fornecedor") or "").strip()[:60],
            "ean": re.sub(r"\D", "", str(dados.get("ean") or ""))[:14],
            "ncm": re.sub(r"\D", "", str(dados.get("ncm") or ""))[:8],
            "controla_estoque": parse_bool(dados.get("controla_estoque"), True),
            "ativo": parse_bool(dados.get("ativo"), True),
            "imagem_base64": dados.get("imagem_base64"),
            "imagem_tipo": dados.get("imagem_tipo"),
            "criado_em": agora,
            "atualizado_em": agora,
        }
        if self.db is not None:
            res = self.db.produtos.insert_one(produto)
            produto["id"] = str(res.inserted_id)
        else:
            produto["id"] = uuid.uuid4().hex[:12]
            self._produtos.append(produto)
        return produto

    def atualizar_produto(self, produto_id, campos):
        permitidos = {"nome", "categoria", "descricao", "preco", "custo",
                      "quantidade", "estoque_minimo", "estoque_meta",
                      "unidades_por_caixa", "embalagem", "fornecedor",
                      "fornecedor_whatsapp", "codigo_fornecedor", "ean", "ncm",
                      "controla_estoque",
                      "ativo", "imagem_base64", "imagem_tipo"}
        campos = {k: v for k, v in campos.items() if k in permitidos}
        for k in ("preco", "custo"):
            if k in campos:
                campos[k] = round(parse_valor(campos[k]), 2)
        for k in ("controla_estoque", "ativo"):
            if k in campos:
                campos[k] = parse_bool(campos[k], True)
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        for k in ("quantidade", "estoque_minimo", "estoque_meta"):
            if k in campos:
                campos[k] = max(0, int(campos[k])) if k != "quantidade" else int(campos[k])
        if "unidades_por_caixa" in campos:
            campos["unidades_por_caixa"] = max(1, int(campos["unidades_por_caixa"]))
        if "fornecedor" in campos:
            campos["fornecedor"] = str(campos["fornecedor"] or "").strip()[:80]
        if "fornecedor_whatsapp" in campos:
            campos["fornecedor_whatsapp"] = re.sub(
                r"\D", "", str(campos["fornecedor_whatsapp"] or ""))[:13]
        if "embalagem" in campos:
            campos["embalagem"] = str(campos["embalagem"] or "").strip()
        if "codigo_fornecedor" in campos:
            campos["codigo_fornecedor"] = str(campos["codigo_fornecedor"] or "").strip()[:60]
        if "ean" in campos:
            campos["ean"] = re.sub(r"\D", "", str(campos["ean"] or ""))[:14]
        if "ncm" in campos:
            campos["ncm"] = re.sub(r"\D", "", str(campos["ncm"] or ""))[:8]
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                oid = ObjectId(produto_id)
            except InvalidId:
                oid = produto_id
            self.db.produtos.update_one({"_id": oid}, {"$set": campos})
        else:
            for p in self._produtos:
                if p["id"] == produto_id:
                    p.update(campos)
        return self.obter_produto(produto_id)

    def excluir_produto(self, produto_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                oid = ObjectId(produto_id)
            except InvalidId:
                oid = produto_id
            return self.db.produtos.delete_one({"_id": oid}).deleted_count > 0
        antes = len(self._produtos)
        self._produtos = [p for p in self._produtos if p["id"] != produto_id]
        return len(self._produtos) < antes

    def ajustar_estoque(self, produto_id, nova_quantidade):
        return self.atualizar_produto(produto_id, {"quantidade": int(nova_quantidade)})

    # ---- pedidos ----
    def proximo_numero_pedido(self):
        if self.db is not None:
            doc = self.db.contadores.find_one_and_update(
                {"_id": "pedido"}, {"$inc": {"seq": 1}},
                upsert=True, return_document=True,
            )
            return int(doc["seq"])
        self._contador_pedido += 1
        return self._contador_pedido

    def criar_pedido(self, pedido):
        pedido["numero"] = self.proximo_numero_pedido()
        pedido["criado_em"] = datetime.now(timezone.utc).isoformat()
        pedido["atualizado_em"] = pedido["criado_em"]
        if self.db is not None:
            res = self.db.pedidos.insert_one(dict(pedido))
            pedido["id"] = str(res.inserted_id)
        else:
            pedido["id"] = uuid.uuid4().hex[:12]
            self._pedidos.append(pedido)
        return pedido

    def listar_pedidos(self, status=None):
        if self.db is not None:
            filtro = {"status": status} if status else {}
            docs = self.db.pedidos.find(filtro).sort("numero", -1)
            return [self._doc(d) for d in docs]
        pedidos = [dict(p) for p in self._pedidos]
        if status:
            pedidos = [p for p in pedidos if p["status"] == status]
        return sorted(pedidos, key=lambda p: p["numero"], reverse=True)

    def obter_pedido(self, pedido_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId

            try:
                doc = self.db.pedidos.find_one({"_id": ObjectId(pedido_id)})
            except InvalidId:
                doc = None
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._pedidos if p["id"] == pedido_id), None)

    def obter_pedido_por_numero(self, numero):
        try:
            numero = int(numero)
        except (TypeError, ValueError):
            return None
        if self.db is not None:
            doc = self.db.pedidos.find_one({"numero": numero})
            return self._doc(doc) if doc else None
        return next((dict(p) for p in self._pedidos if p.get("numero") == numero), None)

    def atualizar_pedido(self, pedido_id, campos):
        campos = dict(campos)
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                oid = ObjectId(pedido_id)
            except InvalidId:
                return None
            self.db.pedidos.update_one({"_id": oid}, {"$set": campos})
        else:
            for ped in self._pedidos:
                if ped["id"] == pedido_id:
                    ped.update(campos)
        return self.obter_pedido(pedido_id)

    def atualizar_status_pedido(self, pedido_id, status):
        if self.db is not None:
            from bson import ObjectId

            self.db.pedidos.update_one(
                {"_id": ObjectId(pedido_id)},
                {"$set": {"status": status,
                          "atualizado_em": datetime.now(timezone.utc).isoformat()}},
            )
        else:
            for p in self._pedidos:
                if p["id"] == pedido_id:
                    p["status"] = status
                    p["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        return self.obter_pedido(pedido_id)

    # ---- entregadores (cadastro + foto) ----
    # A foto fica guardada no banco como base64 pequeno (o navegador já
    # redimensiona para ~512px antes de enviar) e é servida em
    # /api/entregadores/<id>/foto. Assim não depende de pasta de uploads
    # nem some num deploy novo, e o zip vai sem foto de ninguém.
    def listar_entregadores(self):
        if self.db is not None:
            return [self._doc(e) for e in self.db.entregadores.find().sort("nome", 1)]
        return sorted((dict(e) for e in self._entregadores), key=lambda e: e["nome"])

    def obter_entregador(self, entregador_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                doc = self.db.entregadores.find_one({"_id": ObjectId(entregador_id)})
            except InvalidId:
                doc = None
            return self._doc(doc) if doc else None
        return next((dict(e) for e in self._entregadores
                     if e["id"] == entregador_id), None)

    def criar_entregador(self, dados):
        agora = datetime.now(timezone.utc).isoformat()
        entregador = {
            "nome": dados["nome"].strip(),
            "telefone": (dados.get("telefone") or "").strip(),
            "veiculo": (dados.get("veiculo") or "").strip(),
            "placa": (dados.get("placa") or "").strip().upper(),
            "foto_base64": dados.get("foto_base64"),
            "foto_tipo": dados.get("foto_tipo"),
            "ativo": True,
            "criado_em": agora,
            "atualizado_em": agora,
        }
        if self.db is not None:
            res = self.db.entregadores.insert_one(dict(entregador))
            entregador["id"] = str(res.inserted_id)
        else:
            entregador["id"] = uuid.uuid4().hex[:12]
            self._entregadores.append(entregador)
        return entregador

    def atualizar_entregador(self, entregador_id, campos):
        permitidos = {"nome", "telefone", "veiculo", "placa",
                      "foto_base64", "foto_tipo", "ativo"}
        campos = {k: v for k, v in campos.items() if k in permitidos}
        if "placa" in campos and campos["placa"]:
            campos["placa"] = str(campos["placa"]).strip().upper()
        campos["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                oid = ObjectId(entregador_id)
            except InvalidId:
                return None
            self.db.entregadores.update_one({"_id": oid}, {"$set": campos})
        else:
            for e in self._entregadores:
                if e["id"] == entregador_id:
                    e.update(campos)
        return self.obter_entregador(entregador_id)

    # ---- configuração do Mercado Pago (coleção config) ----
    # O Access Token fica SÓ no servidor: nunca volta para o navegador
    # (a tela do caixa recebe só a versão mascarada) e nunca vai para
    # o cardápio/cliente, log ou zip. É credencial sensível: proteja a
    # rede/login do caixa (ainda não há login no sistema).
    def obter_config_mp(self):
        self.garantir_conexao()
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "mercadopago"})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        return dict(self._config_mp) if self._config_mp else None

    def salvar_config_mp(self, config):
        self.garantir_conexao()
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            self.db.config.update_one({"_id": "mercadopago"},
                                      {"$set": config}, upsert=True)
        else:
            self._config_mp = config
        return self.obter_config_mp()

    # ---- abertura/fechamento da loja (coleção config) ----
    def obter_config_loja(self):
        self.garantir_conexao()
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "loja"})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        if MONGO_URI:
            return None  # banco configurado fora do ar: não usa o arquivo local
        return dict(self._config_loja) if self._config_loja else None

    def salvar_config_loja(self, config):
        self.garantir_conexao()
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            self.db.config.update_one({"_id": "loja"},
                                      {"$set": config}, upsert=True)
        else:
            self._config_loja = config
            self._salvar_local()  # empresa sobrevive a reiniciar (sem Mongo)
        return self.obter_config_loja()

    # ---- Pix direto (documento separado do Mercado Pago) ----
    def obter_config_pix(self):
        self.garantir_conexao()
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "pix_direto"})
            if doc:
                doc = dict(doc); doc.pop("_id", None); return doc
            return None
        return dict(self._config_pix) if self._config_pix else None

    def salvar_config_pix(self, config):
        self.garantir_conexao()
        config = dict(config)
        config["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            self.db.config.update_one({"_id": "pix_direto"},
                                      {"$set": config}, upsert=True)
        else:
            self._config_pix = config
        return self.obter_config_pix()

    # ---- senha/sessões do dono (documento separado) ----
    def obter_auth(self):
        self.garantir_conexao()
        if self.db is not None:
            doc = self.db.config.find_one({"_id": "auth_dono"}, {"_id": 0})
            return doc or {}
        if MONGO_URI:
            return {}  # banco configurado fora do ar: não usa o arquivo local
        return dict(self._auth or {})

    def salvar_auth(self, auth):
        self.garantir_conexao()
        if self.db is not None:
            self.db.config.update_one({"_id": "auth_dono"},
                                      {"$set": auth}, upsert=True)
        else:
            self._auth = dict(auth)
            self._salvar_local()  # dono sobrevive a reiniciar (sem Mongo)
        return self.obter_auth()

    # ---- entrada da lista de compra (idempotente) ----
    def registrar_compra_estoque(self, chave, registro):
        if self.db is not None:
            try:
                self.db.compras_estoque.insert_one({"chave": chave, **registro})
                return True
            except Exception as exc:
                if exc.__class__.__name__ == "DuplicateKeyError":
                    return False
                raise
        if chave in self._compras_estoque:
            return False
        self._compras_estoque[chave] = registro
        return True

    # ---- notas fiscais de entrada (XML NF-e / PDF DANFE) ----
    def buscar_nota_entrada(self, chave_duplicidade):
        if not chave_duplicidade:
            return None
        if self.db is not None:
            doc = self.db.notas_entrada.find_one(
                {"chave_duplicidade": chave_duplicidade})
            return self._doc(doc) if doc else None
        for n in self._notas_entrada:
            if n.get("chave_duplicidade") == chave_duplicidade:
                return dict(n)
        return None

    def registrar_nota_entrada(self, registro):
        registro = dict(registro)
        registro.setdefault("criado_em", datetime.now(timezone.utc).isoformat())
        if self.db is not None:
            res = self.db.notas_entrada.insert_one(registro)
            registro["id"] = str(res.inserted_id)
        else:
            registro["id"] = uuid.uuid4().hex[:12]
            self._notas_entrada.append(registro)
        return registro

    def obter_nota_entrada(self, nota_id):
        if self.db is not None:
            from bson import ObjectId
            from bson.errors import InvalidId
            try:
                doc = self.db.notas_entrada.find_one({"_id": ObjectId(nota_id)})
            except InvalidId:
                doc = self.db.notas_entrada.find_one({"_id": nota_id})
            return self._doc(doc) if doc else None
        return next((dict(n) for n in self._notas_entrada
                     if n.get("id") == nota_id), None)

    def listar_notas_entrada(self, limite=30):
        if self.db is not None:
            docs = self.db.notas_entrada.find(
                {}, {"arquivo_base64": 0}).sort("criado_em", -1).limit(limite)
            return [self._doc(d) for d in docs]
        return [{k: v for k, v in n.items() if k != "arquivo_base64"}
                for n in reversed(self._notas_entrada[-limite:])]

    # ---- assinaturas Web Push do dono (coleção push_subscriptions) ----
    # Ligadas ao dono/loja (sistema de uma loja só: dono="dono",
    # loja="principal"). O endpoint é único por aparelho/navegador:
    # ativar de novo no mesmo aparelho atualiza, não duplica.
    def listar_push_subscriptions(self, dono="dono"):
        if self.db is not None:
            docs = self.db.push_subscriptions.find({"dono": dono})
            return [self._doc(d) for d in docs]
        return [dict(x) for x in self._push_subs if x.get("dono") == dono]

    def salvar_push_subscription(self, subscription, dono="dono",
                                 user_agent=""):
        agora = datetime.now(timezone.utc).isoformat()
        registro = {
            "endpoint": subscription["endpoint"],
            "keys": {"p256dh": subscription["keys"]["p256dh"],
                     "auth": subscription["keys"]["auth"]},
            "dono": dono,
            "loja": "principal",
            "user_agent": str(user_agent or "")[:300],
            "atualizado_em": agora,
        }
        if self.db is not None:
            existente = self.db.push_subscriptions.find_one(
                {"endpoint": registro["endpoint"]})
            if not existente:
                registro["criado_em"] = agora
            self.db.push_subscriptions.update_one(
                {"endpoint": registro["endpoint"]},
                {"$set": registro}, upsert=True)
            doc = self.db.push_subscriptions.find_one(
                {"endpoint": registro["endpoint"]})
            return self._doc(doc)
        for atual in self._push_subs:
            if atual.get("endpoint") == registro["endpoint"]:
                atual.update(registro)
                return dict(atual)
        registro["id"] = uuid.uuid4().hex[:12]
        registro["criado_em"] = agora
        self._push_subs.append(registro)
        return dict(registro)

    def remover_push_subscription(self, endpoint):
        if not endpoint:
            return False
        if self.db is not None:
            return self.db.push_subscriptions.delete_one(
                {"endpoint": endpoint}).deleted_count > 0
        antes = len(self._push_subs)
        self._push_subs = [x for x in self._push_subs
                           if x.get("endpoint") != endpoint]
        return len(self._push_subs) < antes

    @staticmethod
    def _doc(doc):
        if doc is None:
            return None
        doc = dict(doc)
        doc["id"] = str(doc.pop("_id"))
        return doc


store = Store()


def erro(mensagem, codigo=400):
    return jsonify({"ok": False, "erro": mensagem}), codigo


@app.errorhandler(413)
def arquivo_grande_demais(_e):
    return erro("Arquivo muito grande (máx. 8 MB). Envie o XML da NF-e ou "
                "um PDF DANFE menor.", 413)



# --------------------------------------------------------------------------
# Login do dono/caixa: senha com hash PBKDF2 + sessão no aparelho (cookie)
# --------------------------------------------------------------------------
# A senha NUNCA fica em texto puro: guarda só o hash PBKDF2 com sal.
# A sessão é um código aleatório no cookie; no banco fica só o hash dele.
# Esqueci a senha: defina a variável de ambiente DONO_SENHA_REDEFINIR com
# uma senha nova e reinicie o serviço — ela vira a senha do dono e derruba
# as sessões abertas. Depois de entrar, troque a senha nos Ajustes e
# APAGUE a variável. (Passo a passo no README.)
SENHA_DONO_MIN = 6
SESSAO_DONO_DIAS = 30
COOKIE_DONO = "cardapio_app_dono"
_tentativas_login = {}
_login_lock = threading.Lock()


def _hash_senha(senha):
    sal = secrets.token_bytes(16)
    iteracoes = 200_000
    derivado = hashlib.pbkdf2_hmac("sha256", senha.encode(), sal, iteracoes)
    return "pbkdf2${}${}${}".format(
        iteracoes, base64.b64encode(sal).decode(),
        base64.b64encode(derivado).decode())


def _conferir_senha(senha, guardado):
    try:
        _, iteracoes, sal_b64, hash_b64 = str(guardado).split("$")
        derivado = hashlib.pbkdf2_hmac(
            "sha256", str(senha).encode(),
            base64.b64decode(sal_b64), int(iteracoes))
        return hmac.compare_digest(base64.b64encode(derivado).decode(), hash_b64)
    except Exception:
        return False


def tem_senha_dono():
    return bool((store.obter_auth() or {}).get("senha_hash"))


def _hash_token_sessao(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def _sessoes_vivas(auth):
    limite = time.time()
    return {h: exp for h, exp in (auth.get("sessoes") or {}).items()
            if float(exp or 0) > limite}


def definir_senha_dono(senha, manter_token=None):
    auth = store.obter_auth()
    auth["senha_hash"] = _hash_senha(senha)
    auth["senha_atualizada_em"] = datetime.now(timezone.utc).isoformat()
    sessoes = _sessoes_vivas(auth)
    if manter_token:
        manter = _hash_token_sessao(manter_token)
        sessoes = {h: e for h, e in sessoes.items() if h == manter}
    else:
        sessoes = {}
    auth["sessoes"] = sessoes
    store.salvar_auth(auth)


def criar_sessao_dono():
    token = secrets.token_urlsafe(32)
    auth = store.obter_auth()
    sessoes = _sessoes_vivas(auth)
    sessoes[_hash_token_sessao(token)] = time.time() + SESSAO_DONO_DIAS * 24 * 3600
    auth["sessoes"] = sessoes
    store.salvar_auth(auth)
    return token


def sessao_dono_valida():
    token = request.cookies.get(COOKIE_DONO) or ""
    if not token or not tem_senha_dono():
        return False
    return bool(_sessoes_vivas(store.obter_auth()).get(_hash_token_sessao(token)))


def encerrar_sessao_dono():
    token = request.cookies.get(COOKIE_DONO) or ""
    if token:
        auth = store.obter_auth()
        sessoes = _sessoes_vivas(auth)
        sessoes.pop(_hash_token_sessao(token), None)
        auth["sessoes"] = sessoes
        store.salvar_auth(auth)


def _resposta_com_cookie_sessao(resposta, token):
    seguro = bool(request.is_secure or request.headers.get(
        "X-Forwarded-Proto", "").lower() == "https")
    resposta.set_cookie(COOKIE_DONO, token,
                        max_age=SESSAO_DONO_DIAS * 24 * 3600,
                        httponly=True, samesite="Lax", secure=seguro, path="/")
    return resposta


def _validar_nova_senha(senha, confirmar):
    senha = str(senha or "")
    if len(senha) < SENHA_DONO_MIN:
        return f"A senha precisa ter pelo menos {SENHA_DONO_MIN} caracteres."
    if confirmar is not None and senha != str(confirmar or ""):
        return "A confirmação não bate com a senha. Digite de novo."
    return None


_senha_redefinir = os.environ.get("DONO_SENHA_REDEFINIR", "").strip()
if len(_senha_redefinir) >= SENHA_DONO_MIN and MONGO_URI and store.db is None:
    print("AVISO: DONO_SENHA_REDEFINIR NÃO aplicada: MongoDB configurado "
          "mas inacessível. Confira o MONGO_URI e reinicie o serviço.")
elif len(_senha_redefinir) >= SENHA_DONO_MIN:
    definir_senha_dono(_senha_redefinir)
    print("Senha do dono redefinida pela variável DONO_SENHA_REDEFINIR. "
          "Entre, troque a senha nos Ajustes e apague a variável.")


def _rota_protegida(caminho, metodo):
    """APIs do dono/caixa/estoque exigem login; cliente/entregador, não."""
    if caminho.startswith("/api/dono/"):
        return True
    if caminho == "/api/pedidos" and metodo == "GET":
        return True
    if re.match(r"^/api/pedidos/[^/]+/(status|confirmar-pagamento|impressao/)", caminho):
        return True
    if caminho == "/api/config/loja" and metodo in ("POST", "PUT"):
        return True
    if caminho.startswith("/api/config/loja/"):
        return True
    if caminho.startswith("/api/config/pix") or caminho.startswith("/api/config/mercadopago"):
        return True
    if caminho == "/api/produtos" and metodo in ("GET", "POST"):
        return True
    if re.match(r"^/api/produtos/[^/]+$", caminho) and metodo in ("PUT", "PATCH", "DELETE"):
        return True
    if re.match(r"^/api/produtos/[^/]+/estoque$", caminho):
        return True
    if re.match(r"^/api/produtos/[^/]+/imagem$", caminho) and metodo in ("POST", "PUT"):
        return True
    if caminho.startswith("/api/impressao/"):
        return True
    if caminho.startswith("/api/lista-compra") or caminho.startswith("/api/vendas"):
        return True
    if caminho.startswith("/api/nota-entrada"):
        return True
    if caminho.startswith("/api/push/"):
        return True
    return False


@app.before_request
def proteger_caixa():
    caminho = request.path
    if caminho in ("/api/dono/sessao", "/api/dono/login",
                   "/api/dono/criar-senha", "/api/dono/logout"):
        return None
    # Primeiro acesso: o cadastro da empresa fica na tela de criar a senha,
    # então a consulta CNPJ é liberada só enquanto não existe senha do dono.
    # Depois disso, volta a exigir login (como as outras rotas da loja).
    if caminho == "/api/config/loja/consultar-cnpj" and not tem_senha_dono():
        return None
    if _rota_protegida(caminho, request.method):
        if not sessao_dono_valida():
            return jsonify({"ok": False, "login_necessario": True,
                            "erro": "Faça login no caixa."}), 401
        return None
    if caminho.startswith(("/caixa/", "/dono/")) and not sessao_dono_valida():
        return redirect("/caixa")
    return None


@app.route("/api/dono/sessao")
def api_dono_sessao():
    return jsonify({"ok": True, "tem_senha": tem_senha_dono(),
                    "logado": sessao_dono_valida(), "modo": store.modo,
                    "banco_ok": store.db is not None or not MONGO_URI})


@app.route("/api/dono/criar-senha", methods=["POST"])
def api_dono_criar_senha():
    """Primeiro acesso: o dono cria a senha dele e já entra."""
    store.garantir_conexao()
    if MONGO_URI and store.db is None:
        return erro("O banco de dados (MongoDB) está inacessível agora, "
                    "então o registro NÃO foi criado — criar sem banco "
                    "faria ele se perder ao reiniciar. Confira a variável "
                    "MONGO_URI no servidor, recarregue a página e tente "
                    "de novo.", 503)
    if tem_senha_dono():
        return erro("A senha do dono já foi criada. Faça login.", 409)
    dados = request.get_json(silent=True) or {}
    problema = _validar_nova_senha(dados.get("senha"), dados.get("confirmar"))
    if problema:
        return erro(problema)
    # Cadastro da empresa (opcional) vem junto da criação da senha: a busca
    # CNPJ só preenche a tela; nada é guardado antes de ele confirmar aqui.
    # Cadastro inválido (CNPJ/UF) avisa antes e não cria a senha, pra ele
    # corrigir ou apagar; erro/limite da ReceitaWS nunca trava este passo.
    cadastro = dados.get("cadastro") if isinstance(dados.get("cadastro"), dict) else {}
    cfg = None
    if any(cadastro.get(campo) not in (None, "")
           and str(cadastro.get(campo)).strip() != ""
           for campo in _CAMPOS_CADASTRO_LOJA):
        cfg = _config_loja()
        problema = _aplicar_cadastro_loja(cfg, cadastro)
        if problema:
            return erro(problema)
    definir_senha_dono(str(dados["senha"]))
    if cfg is not None:
        store.salvar_config_loja(cfg)
    resposta = make_response(jsonify(
        {"ok": True, "mensagem": "Senha criada! Bem-vindo ao caixa. 🍔"}))
    return _resposta_com_cookie_sessao(resposta, criar_sessao_dono())


@app.route("/api/dono/login", methods=["POST"])
def api_dono_login():
    store.garantir_conexao()
    if MONGO_URI and store.db is None:
        return erro("O banco de dados (MongoDB) está inacessível agora e "
                    "não dá pra conferir a senha. Seu registro não foi "
                    "apagado: confira a variável MONGO_URI no servidor, "
                    "recarregue a página e tente entrar de novo.", 503)
    if not tem_senha_dono():
        return erro("Ainda não há senha: crie a senha do dono primeiro.", 409)
    ip = request.remote_addr or "?"
    agora_epoch = time.time()
    with _login_lock:
        falhas = [t for t in _tentativas_login.get(ip, [])
                  if agora_epoch - t < 600]
        _tentativas_login[ip] = falhas
    if len(falhas) >= 10:
        return erro("Muitas tentativas erradas. Espere 10 minutos e tente de novo.", 429)
    dados = request.get_json(silent=True) or {}
    guardado = (store.obter_auth() or {}).get("senha_hash")
    if not _conferir_senha(dados.get("senha") or "", guardado):
        with _login_lock:
            _tentativas_login.setdefault(ip, []).append(agora_epoch)
        return erro("Senha errada. Confira e tente de novo.", 401)
    with _login_lock:
        _tentativas_login.pop(ip, None)
    resposta = make_response(jsonify({"ok": True, "mensagem": "Login feito! 🍔"}))
    return _resposta_com_cookie_sessao(resposta, criar_sessao_dono())


@app.route("/api/dono/logout", methods=["POST"])
def api_dono_logout():
    encerrar_sessao_dono()
    resposta = make_response(jsonify({"ok": True, "mensagem": "Você saiu. Até logo!"}))
    resposta.delete_cookie(COOKIE_DONO, path="/")
    return resposta


@app.route("/api/dono/trocar-senha", methods=["POST"])
def api_dono_trocar_senha():
    dados = request.get_json(silent=True) or {}
    guardado = (store.obter_auth() or {}).get("senha_hash")
    if not _conferir_senha(dados.get("senha_atual") or "", guardado):
        return erro("A senha atual não bate. Confira e tente de novo.", 401)
    problema = _validar_nova_senha(dados.get("nova_senha"), dados.get("confirmar"))
    if problema:
        return erro(problema)
    definir_senha_dono(str(dados["nova_senha"]),
                       manter_token=request.cookies.get(COOKIE_DONO))
    return jsonify({"ok": True,
                    "mensagem": "Senha trocada! As outras sessões abertas foram encerradas."})


# --------------------------------------------------------------------------
# Notificações push (Web Push) pro dono — pedido novo / pagamento aprovado
# --------------------------------------------------------------------------
# Chaves VAPID SÓ por variável de ambiente (nunca no código/zip):
#   VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT (mailto: ou https:)
# Gerar o par (uma vez, fora do servidor):  npx --yes web-push generate-vapid-keys
# Sem as chaves: o botão do caixa avisa que falta configurar e o resto do
# sistema funciona igual (pedido/pagamento nunca travam por causa do push).
# O envio roda em thread separada e qualquer erro é só registrado: push é
# aviso, nunca pode derrubar pedido, caixa, estoque ou pagamento.
def _vapid_config():
    return {
        "public_key": os.environ.get("VAPID_PUBLIC_KEY", "").strip(),
        "private_key": os.environ.get("VAPID_PRIVATE_KEY", "").strip(),
        "subject": os.environ.get("VAPID_SUBJECT", "").strip(),
    }


def _push_configurado(cfg=None):
    cfg = cfg or _vapid_config()
    return bool(cfg["public_key"] and cfg["private_key"]
                and cfg["subject"].startswith(("mailto:", "https://")))


_PUSH_SEM_CONFIG = ("Falta configurar as notificações no servidor: defina "
                    "VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY e VAPID_SUBJECT "
                    "(mailto:seu@email) nas variáveis de ambiente e "
                    "reinicie o serviço.")


def _validar_assinatura_push(dados):
    """Aceita {subscription:{endpoint,keys}} ou o objeto direto do navegador."""
    sub = dados.get("subscription") if isinstance(dados, dict) else None
    if not isinstance(sub, dict):
        sub = dados if isinstance(dados, dict) else {}
    endpoint = str(sub.get("endpoint") or "").strip()
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not endpoint.startswith("https://") or len(endpoint) > 2000:
        return None, "Assinatura de notificação inválida (endpoint)."
    if not p256dh or not auth or len(p256dh) > 500 or len(auth) > 500:
        return None, "Assinatura de notificação inválida (chaves do aparelho)."
    return {"endpoint": endpoint,
            "keys": {"p256dh": p256dh, "auth": auth}}, None


def _enviar_push(assinatura, payload, cfg):
    """Envia 1 push. Retorna (ok, status_http_ou_None, erro_ou_None).
    Assinatura expirada/removida (404/410) é apagada do banco aqui."""
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        return False, None, ("Biblioteca pywebpush não instalada no "
                             "servidor (pip install -r requirements.txt).")
    try:
        webpush(
            subscription_info={"endpoint": assinatura["endpoint"],
                               "keys": assinatura["keys"]},
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=cfg["private_key"],
            vapid_claims={"sub": cfg["subject"]},
            ttl=3600,
            timeout=10,
        )
        return True, 201, None
    except WebPushException as exc:
        status = None
        resposta = getattr(exc, "response", None)
        if resposta is not None:
            status = getattr(resposta, "status_code", None)
        if status in (404, 410):
            # Aparelho desinstalou/revogou: limpa pra não tentar de novo.
            try:
                store.remover_push_subscription(assinatura["endpoint"])
            except Exception:
                pass
            return False, status, "assinatura expirada (removida)"
        return False, status, str(exc)[:300]
    except Exception as exc:  # rede, chave inválida etc.: nunca derruba
        return False, None, str(exc)[:300]


def _notificar_dono(titulo, corpo, url="/caixa", tag="cardapio-app"):
    """Manda o aviso pra todos os aparelhos ativados do dono (síncrono).
    Sem VAPID ou sem aparelho ativado: só registra e volta, sem erro."""
    cfg = _vapid_config()
    if not _push_configurado(cfg):
        print("Push não enviado (sem VAPID configurado):", titulo)
        return {"configurado": False, "enviadas": 0, "removidas": 0,
                "erro": _PUSH_SEM_CONFIG}
    payload = {"title": titulo, "body": corpo, "url": url, "tag": tag,
               "icon": "/static/img/icon-192.png"}
    enviadas = removidas = 0
    for assinatura in store.listar_push_subscriptions():
        ok, status, erro_envio = _enviar_push(assinatura, payload, cfg)
        if ok:
            enviadas += 1
        elif status in (404, 410):
            removidas += 1
        else:
            print(f"Push falhou (HTTP {status}): {erro_envio}")
    return {"configurado": True, "enviadas": enviadas,
            "removidas": removidas, "erro": None}


def _disparar_notificacao_dono(titulo, corpo, url="/caixa", tag="cardapio-app"):
    """Dispara em thread: o pedido/pagamento responde na hora, o push vai
    em seguida sem travar quem pediu."""
    try:
        threading.Thread(target=_notificar_dono,
                         args=(titulo, corpo, url, tag),
                         daemon=True).start()
    except Exception as exc:
        print("Push não disparado:", exc)


def _valor_push(valor):
    try:
        numero = float(valor or 0)
    except (TypeError, ValueError):
        numero = 0.0
    texto = f"{numero:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {texto}"


def _contexto_pedido_push(pedido):
    if (pedido.get("mesa") or "").strip():
        return f"Mesa {str(pedido['mesa']).strip()}"
    return {"entrega": "Entrega", "retirada": "Retirada",
            "balcao": "Balcão"}.get(pedido.get("tipo") or "", "Pedido")


def _push_pedido_novo(pedido):
    forma = {"pix": "Pix", "cartao": "Cartão", "dinheiro": "Dinheiro",
             "mercadopago": "Mercado Pago"}.get(
                 (pedido.get("pagamento") or {}).get("forma") or "", "")
    corpo = f"{_valor_push(pedido.get('total'))} · {_contexto_pedido_push(pedido)}"
    if forma:
        corpo += f" · {forma}"
    _disparar_notificacao_dono(
        f"🧾 Pedido novo #{pedido.get('numero')}", corpo,
        url="/caixa", tag=f"pedido-{pedido.get('numero')}")


def _push_pagamento_aprovado(pedido):
    corpo = (f"{_valor_push(pedido.get('total'))} · "
             f"{_contexto_pedido_push(pedido)} · Mercado Pago")
    _disparar_notificacao_dono(
        f"✅ Pagamento aprovado #{pedido.get('numero')}", corpo,
        url="/caixa", tag=f"pagamento-{pedido.get('numero')}")


@app.route("/api/push/status", methods=["GET"])
def api_push_status():
    cfg = _vapid_config()
    configurado = _push_configurado(cfg)
    return jsonify({
        "ok": True,
        "configurado": configurado,
        "chave_publica": cfg["public_key"] if configurado else None,
        "assinaturas": len(store.listar_push_subscriptions()),
        "mensagem": None if configurado else _PUSH_SEM_CONFIG,
    })


@app.route("/api/push/assinar", methods=["POST"])
def api_push_assinar():
    if not _push_configurado():
        return erro(_PUSH_SEM_CONFIG, 409)
    assinatura, problema = _validar_assinatura_push(
        request.get_json(silent=True) or {})
    if problema:
        return erro(problema)
    store.salvar_push_subscription(
        assinatura, dono="dono",
        user_agent=request.headers.get("User-Agent", ""))
    return jsonify({"ok": True,
                    "mensagem": "Notificações ativadas neste aparelho! 🔔",
                    "assinaturas": len(store.listar_push_subscriptions())})


@app.route("/api/push/desassinar", methods=["POST"])
@app.route("/api/push/assinar", methods=["DELETE"])
def api_push_desassinar():
    dados = request.get_json(silent=True) or {}
    sub = dados.get("subscription") if isinstance(dados.get("subscription"), dict) else {}
    endpoint = str(dados.get("endpoint") or sub.get("endpoint") or "").strip()
    if not endpoint:
        return erro("Informe a assinatura deste aparelho para desativar.")
    removida = store.remover_push_subscription(endpoint)
    return jsonify({"ok": True, "removida": removida,
                    "mensagem": "Notificações desativadas neste aparelho.",
                    "assinaturas": len(store.listar_push_subscriptions())})


@app.route("/sw.js")
def service_worker():
    """Service worker na raiz pra controlar o /caixa (push + clique)."""
    resposta = make_response(app.send_static_file("sw.js"))
    resposta.headers["Service-Worker-Allowed"] = "/"
    resposta.headers["Cache-Control"] = "no-cache"
    resposta.content_type = "application/javascript; charset=utf-8"
    return resposta


@app.route("/manifest.webmanifest")
def manifest_pwa():
    resposta = make_response(app.send_static_file("manifest.webmanifest"))
    resposta.headers["Cache-Control"] = "no-cache"
    resposta.content_type = "application/manifest+json; charset=utf-8"
    return resposta


# --------------------------------------------------------------------------
# Páginas
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return redirect("/cardapio")


@app.route("/cardapio")
def cardapio():
    return render_template("cardapio.html")


def _tela_login(destino):
    """Registro (banco vazio) ou login (já existe dono), sem cache:
    recarregar sempre pergunta ao servidor, nunca mostra tela velha."""
    store.garantir_conexao()
    resposta = make_response(render_template(
        "login_dono.html", tem_senha=tem_senha_dono(), destino=destino,
        banco_indisponivel=bool(MONGO_URI and store.db is None),
        sem_mongo=not MONGO_URI))
    resposta.headers["Cache-Control"] = "no-store"
    return resposta


@app.route("/caixa")
def caixa():
    if not sessao_dono_valida():
        return _tela_login("/caixa")
    return render_template("caixa.html", aba="pedidos")


@app.route("/dono")
@app.route("/admin")
def dono():
    return redirect("/caixa")


@app.route("/entregador")
def entregador():
    return render_template("entregador.html")


@app.route("/estoque")
def estoque():
    if not sessao_dono_valida():
        return _tela_login("/estoque")
    return render_template("caixa.html", aba="estoque")


# --------------------------------------------------------------------------
# API — status
# --------------------------------------------------------------------------
@app.route("/api/status")
def api_status():
    return jsonify({
        "ok": True,
        "modo": store.modo,
        "demonstracao": store.modo == "demonstracao",
        "aviso": ("MODO DEMONSTRAÇÃO em memória: sem MongoDB configurado/acessível, "
                  "os dados não persistem ao reiniciar."
                  if store.modo == "demonstracao" else None),
        "banco": MONGO_DB if store.modo == "mongodb" else None,
        "erro_mongo": store.erro_mongo,
        "produtos": len(store.listar_produtos()),
        "pedidos": len(store.listar_pedidos()),
        "entregadores": len(store.listar_entregadores()),
        "impressao_pendentes": len(_fila_impressao()),
        "loja": _visao_loja(),
    })



# --------------------------------------------------------------------------
# Abertura/fechamento da loja (manual, pelo caixa) + telefone do cliente
# --------------------------------------------------------------------------
LOJA_PADRAO = {
    "aberta": True,
    "mensagem_fechado": "Estamos fechados no momento. Volte no nosso horário de funcionamento!",
    "horario_texto": "",
    "alterado_em": None,
    "alterado_por": "",
    "taxa_entrega": 0.0,
    "tempo_entrega_min": 90,
    "tempo_retirada_min": 60,
    # cadastro da empresa (CNPJ/ReceitaWS, no primeiro acesso/criação da
    # senha) — nunca no cardápio público
    "cnpj": "", "razao_social": "", "nome_fantasia": "", "endereco": "",
    "cep": "", "uf": "", "municipio": "", "situacao_cadastral": "",
    "simples_optante": None,
    "simei_optante": None, "atividade_principal": "",
    "cnpj_ultima_atualizacao": "",
}


def _config_loja():
    cfg = dict(LOJA_PADRAO)
    cfg.update(store.obter_config_loja() or {})
    cfg["aberta"] = parse_bool(cfg.get("aberta"), True)
    try:
        cfg["taxa_entrega"] = max(0.0, round(float(str(cfg.get("taxa_entrega") or 0).replace(",", ".")), 2))
    except (TypeError, ValueError):
        cfg["taxa_entrega"] = 0.0
    for campo, padrao in (("tempo_entrega_min", 90), ("tempo_retirada_min", 60)):
        try:
            cfg[campo] = max(1, min(600, int(cfg.get(campo) or padrao)))
        except (TypeError, ValueError):
            cfg[campo] = padrao
    return cfg


def _visao_loja(cfg=None):
    cfg = cfg or _config_loja()
    return {"aberta": bool(cfg.get("aberta", True)),
            "mensagem_fechado": cfg.get("mensagem_fechado") or LOJA_PADRAO["mensagem_fechado"],
            "horario_texto": cfg.get("horario_texto") or "",
            "alterado_em": cfg.get("alterado_em") or cfg.get("atualizado_em"),
            "alterado_por": cfg.get("alterado_por") or "",
            "taxa_entrega": float(cfg.get("taxa_entrega") or 0),
            "tempo_entrega_min": int(cfg.get("tempo_entrega_min") or 90),
            "tempo_retirada_min": int(cfg.get("tempo_retirada_min") or 60)}


@app.route("/api/loja", methods=["GET"])
@app.route("/api/config/loja", methods=["GET"])
def api_loja_obter():
    """Estado da loja para cardápio e caixa (aberta/fechada + mensagem)."""
    return jsonify({"ok": True, "loja": _visao_loja()})


@app.route("/api/config/loja", methods=["POST", "PUT"])
def api_loja_salvar():
    """Caixa abre/fecha a loja e edita mensagem/horário (texto)."""
    dados = request.get_json(silent=True) or {}
    cfg = _config_loja()
    if "aberta" in dados:
        cfg["aberta"] = parse_bool(dados.get("aberta"), True)
    if "mensagem_fechado" in dados:
        cfg["mensagem_fechado"] = str(dados.get("mensagem_fechado") or "").strip()[:240] \
            or LOJA_PADRAO["mensagem_fechado"]
    if "horario_texto" in dados:
        cfg["horario_texto"] = str(dados.get("horario_texto") or "").strip()[:120]
    if "taxa_entrega" in dados:
        bruto = str(dados.get("taxa_entrega") or "0").replace("R$", "").strip().replace(".", "").replace(",", ".") if isinstance(dados.get("taxa_entrega"), str) and "," in str(dados.get("taxa_entrega")) else dados.get("taxa_entrega")
        try:
            cfg["taxa_entrega"] = max(0.0, round(float(bruto or 0), 2))
        except (TypeError, ValueError):
            return erro("Taxa de entrega inválida: informe um valor em reais, ex.: 7,99.")
    for campo in ("tempo_entrega_min", "tempo_retirada_min"):
        if campo in dados:
            try:
                cfg[campo] = max(1, min(600, int(dados.get(campo))))
            except (TypeError, ValueError):
                return erro("Tempo estimado inválido: informe os minutos, ex.: 90.")
    cfg["alterado_em"] = datetime.now(timezone.utc).isoformat()
    cfg["alterado_por"] = str(dados.get("alterado_por") or "caixa").strip()[:60] or "caixa"
    salva = store.salvar_config_loja(cfg)
    return jsonify({"ok": True, "loja": _visao_loja(salva)})


# --------------------------------------------------------------------------
# Cadastro da empresa / consulta CNPJ (ReceitaWS) — tela de primeiro acesso
# (criação da senha do dono); consulta liberada só antes de existir senha,
# depois só com login. Salva junto da criação da senha, na config da loja.
# Token SOMENTE da variável de ambiente RECEITAWS_TOKEN (nunca no código,
# no banco nem na tela). Sem token: API pública (só cache, até 3/min).
# Com token: comercial /days/30 com Authorization: Bearer.
# --------------------------------------------------------------------------
_CAMPOS_CADASTRO_LOJA = ("cnpj", "razao_social", "nome_fantasia", "endereco",
                         "cep", "uf", "municipio", "situacao_cadastral",
                         "simples_optante", "simei_optante",
                         "atividade_principal", "cnpj_ultima_atualizacao")
_cache_cnpj = {}
_cache_cnpj_lock = threading.Lock()
_CACHE_CNPJ_SEGUNDOS = 24 * 60 * 60


def _cnpj_digitos(valor):
    return "".join(c for c in str(valor or "") if c.isdigit())


def _cnpj_valido(valor):
    """14 dígitos + dígitos verificadores (rejeita sequência repetida)."""
    d = _cnpj_digitos(valor)
    if len(d) != 14 or len(set(d)) == 1:
        return False
    for pos, pesos in ((12, (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)),
                       (13, (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))):
        soma = sum(int(d[i]) * pesos[i] for i in range(pos))
        resto = soma % 11
        if int(d[pos]) != (0 if resto < 2 else 11 - resto):
            return False
    return True


def _visao_cadastro_loja(cfg=None):
    cfg = cfg or _config_loja()
    visao = {campo: cfg.get(campo) for campo in _CAMPOS_CADASTRO_LOJA}
    for campo in ("cnpj", "razao_social", "nome_fantasia", "endereco", "cep",
                  "uf", "municipio", "situacao_cadastral",
                  "atividade_principal", "cnpj_ultima_atualizacao"):
        visao[campo] = str(visao.get(campo) or "")
    return visao


def _texto_atividade(valor):
    if isinstance(valor, list) and valor:
        valor = valor[0]
    if isinstance(valor, dict):
        codigo = str(valor.get("code") or valor.get("codigo") or "").strip()
        texto = str(valor.get("text") or valor.get("texto") or "").strip()
        return " — ".join(x for x in (codigo, texto) if x)
    return str(valor or "").strip()


def _optante(valor):
    if isinstance(valor, dict):
        valor = valor.get("optante")
    if valor is None or valor == "":
        return None
    if isinstance(valor, bool):
        return valor
    return str(valor).strip().lower() in ("1", "true", "sim", "s", "optante")


def _normalizar_receitaws(dados, cnpj):
    endereco = ", ".join(x for x in (
        str(dados.get("logradouro") or "").strip(),
        str(dados.get("numero") or "").strip(),
        str(dados.get("complemento") or "").strip(),
        str(dados.get("bairro") or "").strip()) if x)
    return {
        "cnpj": cnpj,
        "razao_social": str(dados.get("nome") or "").strip(),
        "nome_fantasia": str(dados.get("fantasia") or "").strip(),
        "uf": str(dados.get("uf") or "").strip().upper()[:2],
        "municipio": str(dados.get("municipio") or "").strip(),
        "situacao_cadastral": str(dados.get("situacao") or "").strip(),
        "simples_optante": _optante(dados.get("simples")),
        "simei_optante": _optante(dados.get("simei")),
        "atividade_principal": _texto_atividade(dados.get("atividade_principal")),
        "cnpj_ultima_atualizacao": str(dados.get("ultima_atualizacao") or "").strip(),
        "endereco": endereco,
        "cep": str(dados.get("cep") or "").strip(),
        # só para conferir na tela; não são guardados na config
        "email": str(dados.get("email") or "").strip(),
        "telefone": str(dados.get("telefone") or "").strip(),
    }


def _consultar_receitaws(cnpj):
    """Devolve (empresa, erro, codigo_http). Cache de 24h por CNPJ."""
    agora = time.time()
    with _cache_cnpj_lock:
        guardado = _cache_cnpj.get(cnpj)
        if guardado and agora - guardado[0] < _CACHE_CNPJ_SEGUNDOS:
            return dict(guardado[1]), None, 200
    token = os.environ.get("RECEITAWS_TOKEN", "").strip()
    url = f"https://receitaws.com.br/v1/cnpj/{cnpj}"
    cabecalhos = {"Accept": "application/json"}
    if token:
        url += "/days/30"
        cabecalhos["Authorization"] = f"Bearer {token}"
    pedido = urllib.request.Request(url, headers=cabecalhos, method="GET")
    try:
        with urllib.request.urlopen(pedido, timeout=10) as resposta:
            dados = json.loads(resposta.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            corpo = json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            corpo = {}
        mensagem = str(corpo.get("message") or corpo.get("mensagem") or "")
        if exc.code == 404 or "não encontrado" in mensagem.lower() \
                or "nao encontrado" in mensagem.lower():
            return None, "CNPJ não encontrado na Receita. Confira os números ou preencha manualmente.", 404
        if exc.code == 429:
            return None, "Limite de consultas atingido (API pública: até 3 por minuto). Espere um pouco e tente de novo, ou preencha manualmente.", 429
        if exc.code == 402:
            return None, "Cota da ReceitaWS esgotada (402). Confira o plano/token ou preencha manualmente.", 402
        if exc.code in (401, 403):
            return None, "ReceitaWS recusou o token (RECEITAWS_TOKEN). Confira a variável no servidor ou preencha manualmente.", 502
        if exc.code == 504:
            return None, "A ReceitaWS demorou demais (504). Tente de novo em instantes ou preencha manualmente.", 504
        return None, f"A ReceitaWS respondeu erro {exc.code}. Tente de novo ou preencha manualmente.", 502
    except (TimeoutError, urllib.error.URLError):
        return None, "Não consegui falar com a ReceitaWS agora (rede/timeout). Tente de novo ou preencha manualmente.", 504
    except (ValueError, UnicodeDecodeError):
        return None, "A ReceitaWS respondeu algo que não consegui ler. Tente de novo ou preencha manualmente.", 502
    if not isinstance(dados, dict) or str(dados.get("status") or "").upper() == "ERROR":
        mensagem = str((dados or {}).get("message") or "")
        if "não encontrado" in mensagem.lower() or "nao encontrado" in mensagem.lower():
            return None, "CNPJ não encontrado na Receita. Confira os números ou preencha manualmente.", 404
        if "limite" in mensagem.lower() or "too many" in mensagem.lower():
            return None, "Limite de consultas atingido (API pública: até 3 por minuto). Espere um pouco e tente de novo, ou preencha manualmente.", 429
        return None, (mensagem or "A ReceitaWS não devolveu os dados. Tente de novo ou preencha manualmente."), 502
    empresa = _normalizar_receitaws(dados, cnpj)
    with _cache_cnpj_lock:
        _cache_cnpj[cnpj] = (agora, dict(empresa))
    return empresa, None, 200


@app.route("/api/config/loja/cadastro", methods=["GET"])
def api_loja_cadastro_obter():
    return jsonify({"ok": True, "cadastro": _visao_cadastro_loja()})


def _aplicar_cadastro_loja(cfg, dados):
    """Valida e aplica o cadastro (editado à mão: manual manda) em cfg.
    Devolve a mensagem de erro, ou None se estiver tudo certo. Não salva."""
    if "cnpj" in dados:
        cnpj = _cnpj_digitos(dados.get("cnpj"))
        if cnpj and not _cnpj_valido(cnpj):
            return "CNPJ inválido: confira os 14 dígitos (o dígito verificador não bate)."
        cfg["cnpj"] = cnpj
    limites = {"razao_social": 200, "nome_fantasia": 200, "endereco": 300,
               "cep": 12, "municipio": 120, "situacao_cadastral": 60,
               "atividade_principal": 300, "cnpj_ultima_atualizacao": 60}
    for campo, limite in limites.items():
        if campo in dados:
            cfg[campo] = str(dados.get(campo) or "").strip()[:limite]
    if "uf" in dados:
        uf = str(dados.get("uf") or "").strip().upper()
        if uf and not re.fullmatch(r"[A-Z]{2}", uf):
            return "UF inválida: informe a sigla com 2 letras, ex.: SP."
        cfg["uf"] = uf
    for campo in ("simples_optante", "simei_optante"):
        if campo in dados:
            cfg[campo] = _optante(dados.get(campo))
    return None


@app.route("/api/config/loja/cadastro", methods=["POST", "PUT"])
def api_loja_cadastro_salvar():
    """Salva o cadastro editado à mão (manual manda) na config da loja.
    Rota mantida (login do dono) p/ não perder dado já guardado; a tela do
    cadastro é a do primeiro acesso, junto da criação da senha."""
    dados = request.get_json(silent=True) or {}
    cfg = _config_loja()
    problema = _aplicar_cadastro_loja(cfg, dados)
    if problema:
        return erro(problema)
    salva = store.salvar_config_loja(cfg)
    return jsonify({"ok": True, "cadastro": _visao_cadastro_loja(salva),
                    "loja": _visao_loja(salva)})


@app.route("/api/config/loja/consultar-cnpj", methods=["POST"])
def api_loja_consultar_cnpj():
    """Consulta na ReceitaWS e devolve p/ preencher a tela do primeiro
    acesso (não salva sozinho: guarda junto quando ele cria a senha)."""
    dados = request.get_json(silent=True) or {}
    cnpj = _cnpj_digitos(dados.get("cnpj"))
    if len(cnpj) != 14:
        return erro("Informe o CNPJ com 14 dígitos.")
    if not _cnpj_valido(cnpj):
        return erro("CNPJ inválido: confira os números (o dígito verificador não bate).")
    empresa, problema, codigo = _consultar_receitaws(cnpj)
    if problema:
        return erro(problema, codigo)
    return jsonify({"ok": True, "empresa": empresa})


def normalizar_telefone(valor):
    """Valida telefone BR simples e devolve formatado, ou None.

    Aceita com/sem máscara e com/sem +55. Exige DDD + 8 dígitos (fixo)
    ou DDD + 9 dígitos começando com 9 (celular/WhatsApp)."""
    digitos = "".join(c for c in str(valor or "") if c.isdigit())
    if len(digitos) in (12, 13) and digitos.startswith("55"):
        digitos = digitos[2:]
    if len(digitos) not in (10, 11):
        return None
    ddd, numero = digitos[:2], digitos[2:]
    if not (11 <= int(ddd) <= 99):
        return None
    if len(numero) == 9 and not numero.startswith("9"):
        return None
    if len(numero) == 8:
        return f"({ddd}) {numero[:4]}-{numero[4:]}"
    return f"({ddd}) {numero[:5]}-{numero[5:]}"



# --------------------------------------------------------------------------
# Pix direto na chave do dono (bloco verde) — separado do Mercado Pago
# QR/copia e cola BR Code com o valor certinho, sem taxa. Pix direto NÃO
# confirma sozinho: o dono vê o dinheiro na conta e confirma no caixa
# com o código anti-calote deste pedido (print não é pagamento).
# --------------------------------------------------------------------------
PIX_PADRAO = {"ativo": True, "chave": "", "nome": "", "cidade": ""}


def _config_pix():
    cfg = dict(PIX_PADRAO)
    cfg.update({k: v for k, v in (store.obter_config_pix() or {}).items()
                if k in PIX_PADRAO})
    cfg["ativo"] = parse_bool(cfg.get("ativo"), True)
    return cfg


def _pix_configurado(cfg=None):
    cfg = cfg or _config_pix()
    return bool(cfg.get("ativo") and (cfg.get("chave") or "").strip())


def _visao_config_pix(cfg):
    return {"ativo": bool(cfg.get("ativo")),
            "configurado": _pix_configurado(cfg),
            "chave": cfg.get("chave") or "",
            "nome": cfg.get("nome") or "",
            "cidade": cfg.get("cidade") or ""}


@app.route("/api/config/pix", methods=["GET"])
def api_config_pix_obter():
    return jsonify({"ok": True, "config": _visao_config_pix(_config_pix())})


@app.route("/api/config/pix", methods=["POST", "PUT"])
def api_config_pix_salvar():
    """Salva SÓ o Pix direto — não mexe no Mercado Pago."""
    dados = request.get_json(silent=True) or {}
    cfg = _config_pix()
    if "ativo" in dados:
        cfg["ativo"] = parse_bool(dados.get("ativo"), True)
    for campo in ("chave", "nome", "cidade"):
        if campo in dados:
            cfg[campo] = str(dados.get(campo) or "").strip()
    if cfg["ativo"] and cfg["chave"] and not cfg["nome"]:
        return erro("Informe o nome do recebedor do Pix (como está no banco).")
    if cfg["ativo"] and cfg["chave"] and not cfg["cidade"]:
        return erro("Informe a cidade do recebedor do Pix.")
    store.salvar_config_pix(cfg)
    return jsonify({"ok": True, "config": _visao_config_pix(_config_pix())})


def _sem_acento(texto, limite):
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = re.sub(r"[^A-Za-z0-9 ]", "", texto).strip().upper()
    return (texto or "RECEBEDOR")[:limite]


def _tlv(campo, valor):
    return f"{campo}{len(valor):02d}{valor}"


def _crc16(payload):
    crc = 0xFFFF
    for byte in payload.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return f"{crc:04X}"


def gerar_pix_copia_e_cola(chave, nome, cidade, valor, txid):
    """BR Code Pix estático com valor. txid: só letras/números, até 25."""
    txid = re.sub(r"[^A-Za-z0-9]", "", str(txid or ""))[:25] or "PEDIDO"
    conta = _tlv("00", "br.gov.bcb.pix") + _tlv("01", str(chave).strip())
    payload = (_tlv("00", "01") + _tlv("26", conta) + _tlv("52", "0000")
               + _tlv("53", "986") + _tlv("54", f"{float(valor):.2f}")
               + _tlv("58", "BR") + _tlv("59", _sem_acento(nome, 25))
               + _tlv("60", _sem_acento(cidade, 15))
               + _tlv("62", _tlv("05", txid)) + "6304")
    return payload + _crc16(payload)


def _qr_png(texto):
    import qrcode
    img = qrcode.make(texto, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


CODIGO_ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sem I, L, O, 0, 1


def gerar_codigo_pix():
    """Código curto e único do pedido Pix (anti-calote)."""
    while True:
        codigo = "".join(secrets.choice(CODIGO_ALFABETO) for _ in range(6))
        if not any(p.get("codigo_pix_confirmacao") == codigo
                   for p in store.listar_pedidos()):
            return codigo


# Taxa do cartão incluída (gross-up): cliente paga a taxa, dono recebe cheio
def taxa_cartao_percent(cfg, tipo, parcelas=1):
    if tipo == "debito":
        return float(cfg.get("taxa_debito_percent") or 0)
    if tipo == "credito":
        base = float(cfg.get("taxa_credito_1x_percent") or 0)
        extra = float(cfg.get("taxa_credito_parcela_extra_percent") or 0)
        return base + extra * max(0, int(parcelas or 1) - 1)
    return 0.0


def total_com_taxa(valor_pedido, taxa_percent):
    """total = pedido / (1 - taxa/100), para cima no centavo."""
    taxa = float(taxa_percent or 0)
    if taxa <= 0:
        return round(float(valor_pedido), 2)
    if taxa >= 100:
        raise ValueError("Taxa do cartão inválida (100% ou mais).")
    bruto = float(valor_pedido) / (1 - taxa / 100.0)
    return math.ceil(bruto * 100 - 1e-9) / 100.0


# --------------------------------------------------------------------------
# Mercado Pago — configuração (caixa), checkout (cardápio) e webhook
# Checkout Pro: POST /checkout/preferences; consulta: GET /v1/payments/<id>.
# Cobrança na conta do lojista configurada. Sem split/marketplace fee.
# --------------------------------------------------------------------------
MP_API = "https://api.mercadopago.com"
MP_PADRAO = {
    "ativo": False, "access_token": "", "public_key": "", "nome_loja": "",
    "url_publica": "", "modo": "teste",
    "metodos": {"pix": True, "credito": True, "debito": True, "boleto": False},
    "parcelas_max": 12, "parcelado_sem_juros": False,
    # Taxas estimadas da operadora (%): confira na conta do Mercado Pago,
    # variam por parcela/prazo. No cartão a taxa entra no valor do cliente
    # (gross-up) para o dono receber o valor do pedido cheio.
    "taxa_debito_percent": 1.99,
    "taxa_credito_1x_percent": 4.99,
    "taxa_credito_parcela_extra_percent": 1.50,
}


def _config_mp():
    cfg = dict(MP_PADRAO)
    cfg["metodos"] = dict(MP_PADRAO["metodos"])
    salva = store.obter_config_mp() or {}
    for k, v in salva.items():
        if k == "metodos" and isinstance(v, dict):
            cfg["metodos"].update({m: bool(v.get(m, cfg["metodos"][m]))
                                   for m in cfg["metodos"]})
        elif k in cfg:
            cfg[k] = v
    cfg["parcelas_max"] = max(1, min(12, int(cfg.get("parcelas_max") or 12)))
    return cfg


def _mp_configurado(cfg=None):
    cfg = cfg or _config_mp()
    return bool(cfg.get("ativo") and (cfg.get("access_token") or "").strip())


def _mascarar_token(token):
    token = (token or "").strip()
    if not token:
        return ""
    return "••••" + token[-4:] if len(token) > 4 else "••••"


def _visao_config_mp(cfg):
    """Para a tela do caixa: token NUNCA volta inteiro, só mascarado."""
    return {
        "ativo": bool(cfg.get("ativo")),
        "configurado": _mp_configurado(cfg),
        "access_token_mascarado": _mascarar_token(cfg.get("access_token")),
        "tem_access_token": bool((cfg.get("access_token") or "").strip()),
        "public_key": cfg.get("public_key") or "",
        "nome_loja": cfg.get("nome_loja") or "",
        "url_publica": cfg.get("url_publica") or "",
        "modo": cfg.get("modo") or "teste",
        "metodos": cfg["metodos"],
        "parcelas_max": cfg["parcelas_max"],
        "parcelado_sem_juros": bool(cfg.get("parcelado_sem_juros")),
        "taxa_debito_percent": float(cfg.get("taxa_debito_percent") or 0),
        "taxa_credito_1x_percent": float(cfg.get("taxa_credito_1x_percent") or 0),
        "taxa_credito_parcela_extra_percent": float(
            cfg.get("taxa_credito_parcela_extra_percent") or 0),
    }


def _mp_http(metodo, caminho, token, corpo=None):
    """Chamada à API do Mercado Pago (isolada para poder testar com mock).

    Retorna (status_http, json). Nunca registra o token em log."""
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = urllib.request.Request(
        MP_API + caminho, data=dados, method=metodo,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except Exception:
            return exc.code, {}


def _tipos_excluidos(cfg):
    """Método desligado no caixa -> excluded_payment_types do Checkout Pro."""
    m = cfg["metodos"]
    excluidos = []
    if not m.get("pix"):
        excluidos.append({"id": "bank_transfer"})   # Pix
    if not m.get("credito"):
        excluidos.append({"id": "credit_card"})
    if not m.get("debito"):
        excluidos.append({"id": "debit_card"})
    if not m.get("boleto"):
        excluidos.append({"id": "ticket"})          # boleto
    return excluidos


def _montar_preferencia_mp(pedido, cfg, base_url):
    pag = pedido.get("pagamento") or {}
    tipo = pag.get("mp_tipo")
    total_cliente = pag.get("total_cliente")
    if tipo and total_cliente:
        # Um item só com o total JÁ com a taxa do cartão incluída.
        base = (cfg.get("url_publica") or base_url or "").rstrip("/")
        excluidos = []
        for nome_tipo, mp_id in (("pix", "bank_transfer"),
                                 ("credito", "credit_card"),
                                 ("debito", "debit_card"),
                                 ("boleto", "ticket")):
            if nome_tipo != tipo:
                excluidos.append({"id": mp_id})
        parcelas = int(pag.get("parcelas") or 1) if tipo == "credito" else 1
        pref = {
            "items": [{"title": f"Pedido #{pedido.get('numero')} — Cardápio Digital"[:120],
                       "quantity": 1,
                       "unit_price": round(float(total_cliente), 2),
                       "currency_id": "BRL"}],
            "external_reference": str(pedido["id"]),
            "payment_methods": {
                "excluded_payment_types": excluidos,
                "installments": parcelas,
                "default_installments": parcelas,
            },
            "back_urls": {
                "success": f"{base}/pagamento/retorno/sucesso?pedido={pedido['id']}",
                "pending": f"{base}/pagamento/retorno/pendente?pedido={pedido['id']}",
                "failure": f"{base}/pagamento/retorno/falha?pedido={pedido['id']}",
            },
            "metadata": {"pedido_numero": pedido.get("numero"),
                         "valor_pedido_sem_taxa": pedido.get("total")},
        }
        if (cfg.get("nome_loja") or "").strip():
            pref["statement_descriptor"] = cfg["nome_loja"].strip()[:22]
        if base.startswith("https://"):
            pref["auto_return"] = "approved"
            pref["notification_url"] = f"{base}/webhook/mercadopago"
        return pref
    itens = []
    for item in pedido.get("itens", []):
        unitario = float(item.get("preco") or 0) + sum(
            float(a.get("preco") or 0) for a in item.get("adicionais") or [])
        titulo = item.get("nome") or "Item"
        ads = ", ".join(a.get("nome") or "" for a in item.get("adicionais") or [])
        if ads:
            titulo = f"{titulo} (+ {ads})"
        itens.append({"title": titulo[:120],
                      "quantity": int(item.get("quantidade") or 1),
                      "unit_price": round(unitario, 2),
                      "currency_id": "BRL"})
    taxa = float(pedido.get("taxa_entrega") or 0)
    if taxa > 0:
        itens.append({"title": "Taxa de entrega", "quantity": 1,
                      "unit_price": round(taxa, 2), "currency_id": "BRL"})
    base = (cfg.get("url_publica") or base_url or "").rstrip("/")
    pref = {
        "items": itens,
        "external_reference": str(pedido["id"]),
        "payment_methods": {
            "excluded_payment_types": _tipos_excluidos(cfg),
            "installments": cfg["parcelas_max"],
            "default_installments": 1,
        },
        "back_urls": {
            "success": f"{base}/pagamento/retorno/sucesso?pedido={pedido['id']}",
            "pending": f"{base}/pagamento/retorno/pendente?pedido={pedido['id']}",
            "failure": f"{base}/pagamento/retorno/falha?pedido={pedido['id']}",
        },
        "metadata": {"pedido_numero": pedido.get("numero")},
    }
    if (cfg.get("nome_loja") or "").strip():
        pref["statement_descriptor"] = cfg["nome_loja"].strip()[:22]
    if base.startswith("https://"):
        pref["auto_return"] = "approved"
        # Webhook só com URL pública: o Mercado Pago precisa alcançar o servidor
        pref["notification_url"] = f"{base}/webhook/mercadopago"
    return pref


def _criar_checkout_mp(pedido, cfg, base_url):
    """Cria a preferência e devolve (init_point, preference_id)."""
    status, resp = _mp_http("POST", "/checkout/preferences",
                            cfg["access_token"].strip(),
                            _montar_preferencia_mp(pedido, cfg, base_url))
    init_point = resp.get("init_point") or resp.get("sandbox_init_point")
    if status not in (200, 201) or not init_point:
        raise RuntimeError(
            "O Mercado Pago recusou a criação do checkout "
            f"(HTTP {status}). Confira Access Token, métodos e parcelas "
            "na aba Pagamentos do caixa.")
    return init_point, resp.get("id")


@app.route("/api/config/mercadopago", methods=["GET"])
def api_config_mp_obter():
    return jsonify({"ok": True, "config": _visao_config_mp(_config_mp()),
                    "modo_servidor": store.modo})


@app.route("/api/config/mercadopago", methods=["POST", "PUT"])
def api_config_mp_salvar():
    dados = request.get_json(silent=True) or {}
    cfg = _config_mp()
    if "ativo" in dados:
        cfg["ativo"] = parse_bool(dados.get("ativo"), False)
    token = (dados.get("access_token") or "").strip()
    # Campo vazio/mascarado = manter o token já salvo (ele nunca volta p/ tela)
    if dados.get("remover_token"):
        cfg["access_token"] = ""
    elif token and "•" not in token:
        cfg["access_token"] = token
    for campo in ("public_key", "nome_loja", "url_publica"):
        if campo in dados:
            cfg[campo] = str(dados.get(campo) or "").strip()
    cfg["url_publica"] = cfg["url_publica"].rstrip("/")
    if dados.get("modo") in ("teste", "producao"):
        cfg["modo"] = dados["modo"]
    if isinstance(dados.get("metodos"), dict):
        for m in cfg["metodos"]:
            if m in dados["metodos"]:
                cfg["metodos"][m] = parse_bool(dados["metodos"][m], False)
    if "parcelas_max" in dados:
        try:
            cfg["parcelas_max"] = max(1, min(12, int(dados["parcelas_max"])))
        except (TypeError, ValueError):
            return erro("Parcelas máximas: informe um número de 1 a 12.")
    if "parcelado_sem_juros" in dados:
        cfg["parcelado_sem_juros"] = parse_bool(
            dados.get("parcelado_sem_juros"), False)
    for campo in ("taxa_debito_percent", "taxa_credito_1x_percent",
                  "taxa_credito_parcela_extra_percent"):
        if campo in dados:
            try:
                valor = parse_valor(dados[campo])
            except (TypeError, ValueError):
                return erro("Taxa inválida: informe a porcentagem, ex.: 4,99.")
            if valor < 0 or valor >= 50:
                return erro("Taxa precisa ficar entre 0% e 50%.")
            cfg[campo] = valor
    if cfg["ativo"] and not cfg["access_token"]:
        return erro("Para ativar o Mercado Pago, informe o Access Token "
                    "da conta do lojista.")
    if cfg["ativo"] and not any(cfg["metodos"].values()):
        return erro("Ative pelo menos um método de pagamento "
                    "(Pix, crédito, débito ou boleto).")
    salva = store.salvar_config_mp(cfg)
    return jsonify({"ok": True, "config": _visao_config_mp(_config_mp()),
                    "atualizado_em": (salva or {}).get("atualizado_em")})


@app.route("/api/config/mercadopago/testar", methods=["POST"])
def api_config_mp_testar():
    """Valida a credencial sem criar cobrança (GET /users/me)."""
    dados = request.get_json(silent=True) or {}
    token = (dados.get("access_token") or "").strip()
    if not token or "•" in token:
        token = (_config_mp().get("access_token") or "").strip()
    if not token:
        return erro("Sem Access Token para testar: cole o token do "
                    "Mercado Pago Developers e salve/teste de novo.")
    if len(token) < 20 or " " in token:
        return erro("Access Token com formato estranho: confira se copiou "
                    "inteiro, sem espaços.")
    try:
        status, resp = _mp_http("GET", "/users/me", token)
    except Exception:
        return erro("Não consegui falar com o Mercado Pago agora "
                    "(sem internet no servidor?). Tente de novo.", 502)
    if status != 200:
        return erro(f"O Mercado Pago recusou essa credencial (HTTP {status}). "
                    "Confira se é o Access Token da aplicação certa "
                    "(teste ou produção).", 400)
    return jsonify({"ok": True,
                    "mensagem": "Credencial aceita pelo Mercado Pago"
                                + (f" — conta: {resp.get('nickname')}"
                                   if resp.get("nickname") else "") + ".",
                    "conta": resp.get("nickname"),
                    "site_id": resp.get("site_id")})


@app.route("/api/cardapio/pagamentos", methods=["GET"])
def api_cardapio_pagamentos():
    """O que o cardápio pode mostrar ao cliente (sem nenhum token)."""
    cfg = _config_mp()
    pix = _config_pix()
    return jsonify({"ok": True,
        "pix_direto": {"ativo": _pix_configurado(pix),
                       "nome": pix.get("nome") or "",
                       "cidade": pix.get("cidade") or ""},
        "mercadopago": {
        "ativo": _mp_configurado(cfg),
        "metodos": cfg["metodos"],
        "parcelas_max": cfg["parcelas_max"],
        "parcelado_sem_juros": bool(cfg.get("parcelado_sem_juros")),
        "nome_loja": cfg.get("nome_loja") or "",
        "public_key": cfg.get("public_key") or "",
        "taxa_debito_percent": float(cfg.get("taxa_debito_percent") or 0),
        "taxa_credito_1x_percent": float(cfg.get("taxa_credito_1x_percent") or 0),
        "taxa_credito_parcela_extra_percent": float(
            cfg.get("taxa_credito_parcela_extra_percent") or 0),
    }})


@app.route("/pagamento/retorno/<resultado>")
def pagamento_retorno(resultado):
    if resultado not in ("sucesso", "pendente", "falha"):
        resultado = "pendente"
    pedido_id = (request.args.get("pedido")
                 or request.args.get("external_reference") or "")
    return render_template("pagamento_retorno.html", resultado=resultado,
                           pedido_id=pedido_id)


@app.route("/pedido/<pedido_id>")
def tela_sucesso_pedido(pedido_id):
    """Tela grande do pedido para o cliente apresentar no caixa/balcão
    (selo AGUARDANDO/PAGO + código anti-calote do Pix)."""
    return render_template("pagamento_retorno.html", resultado="acompanhar",
                           pedido_id=pedido_id)


@app.route("/api/pedidos/<pedido_id>/mercadopago/checkout", methods=["POST"])
def api_checkout_mp(pedido_id):
    """(Re)gera o link de checkout de um pedido aguardando pagamento."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    cfg = _config_mp()
    if not _mp_configurado(cfg):
        return erro("Mercado Pago não está ativado/configurado no caixa.", 409)
    if pedido.get("pagamento_status") == "aprovado":
        return erro("Este pedido já está pago.", 409)
    if pedido.get("status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    try:
        init_point, pref_id = _criar_checkout_mp(pedido, cfg, request.url_root)
    except Exception as exc:
        return erro(str(exc), 502)
    mp = dict(pedido.get("pagamento_mp") or {})
    mp.update({"preference_id": pref_id, "checkout_url": init_point})
    atualizado = store.atualizar_pedido(pedido_id, {
        "pagamento_status": "aguardando", "pagamento_mp": mp})
    return jsonify({"ok": True, "checkout_url": init_point,
                    "pedido": atualizado})


_MP_STATUS = {"approved": "aprovado", "pending": "pendente",
              "in_process": "pendente", "in_mediation": "pendente",
              "authorized": "pendente", "rejected": "recusado",
              "cancelled": "cancelado", "refunded": "cancelado",
              "charged_back": "cancelado"}


@app.route("/webhook/mercadopago", methods=["POST"])
def webhook_mercadopago():
    """Notificação do Mercado Pago: NUNCA confia só no corpo — consulta
    o pagamento na API e casa pelo external_reference (= id do pedido)."""
    dados = request.get_json(silent=True) or {}
    pagamento_id = ((dados.get("data") or {}).get("id")
                    or dados.get("id")
                    or request.args.get("data.id")
                    or request.args.get("id"))
    tipo = dados.get("type") or dados.get("topic") or request.args.get("type")
    if not pagamento_id or (tipo and tipo not in ("payment", "pagamento")):
        return jsonify({"ok": True, "ignorado": True}), 200
    cfg = _config_mp()
    if not (cfg.get("access_token") or "").strip():
        return jsonify({"ok": True, "ignorado": "sem token configurado"}), 200
    try:
        status_http, pag = _mp_http("GET", f"/v1/payments/{pagamento_id}",
                                    cfg["access_token"].strip())
    except Exception:
        return jsonify({"ok": False, "erro": "consulta falhou"}), 502
    if status_http != 200:
        return jsonify({"ok": True, "ignorado": f"pagamento HTTP {status_http}"}), 200
    pedido = store.obter_pedido(str(pag.get("external_reference") or ""))
    if not pedido:
        return jsonify({"ok": True, "ignorado": "pedido não encontrado"}), 200
    novo = _MP_STATUS.get(str(pag.get("status") or ""), "pendente")
    ja_estava_aprovado = pedido.get("pagamento_status") == "aprovado"
    if novo == "aprovado":
        _confirmar_pagamento(pedido, "webhook_mercadopago")
    elif novo == "cancelado" and pedido.get("status") not in ("entregue", "finalizado"):
        devolver_estoque_pedido(pedido)
    mp = dict(pedido.get("pagamento_mp") or {})
    mp.update({
        "payment_id": str(pag.get("id") or pagamento_id),
        "status_mp": pag.get("status"),
        "metodo": pag.get("payment_method_id"),
        "tipo_metodo": pag.get("payment_type_id"),
        "parcelas": pag.get("installments"),
        "valor": pag.get("transaction_amount"),
        "atualizado_em": datetime.now(timezone.utc).isoformat(),
    })
    campos = {"pagamento_status": novo, "pagamento_mp": mp,
              "pagamento": pedido.get("pagamento"),
              "estoque_baixado": pedido.get("estoque_baixado"),
              "estoque_devolvido": pedido.get("estoque_devolvido")}
    if novo == "cancelado" and pedido.get("status") not in ("entregue", "finalizado"):
        campos["status"] = "cancelado"
        if pedido.get("tipo") == "entrega":
            campos["entrega_status"] = "cancelado"
    store.atualizar_pedido(pedido["id"], campos)
    if novo == "aprovado" and not ja_estava_aprovado:
        # Aviso pro dono (só na virada pra aprovado, sem repetir a cada
        # webhook). Confirmação manual no caixa não avisa: foi ele mesmo.
        _push_pagamento_aprovado(pedido)
    return jsonify({"ok": True, "pedido_numero": pedido.get("numero"),
                    "pagamento_status": novo}), 200


# --------------------------------------------------------------------------
# API — produtos / estoque
# Custo/lucro são internos: só aparecem na visão do estoque/caixa
# (/api/produtos). A visão pública do cardápio (/api/cardapio/produtos)
# nunca traz custo, lucro nem a imagem em base64.
# --------------------------------------------------------------------------

# Estoque em unidades: reserva aguardando pagamento, baixa na venda paga
def _campos_estoque(produto):
    """Produtos antigos ganham os campos novos sem perder nada."""
    p = dict(produto)
    p.setdefault("estoque_meta", 0)
    p.setdefault("unidades_por_caixa", 1)
    p.setdefault("embalagem", "Unidade avulsa (sem caixa)")
    p.setdefault("fornecedor", "")
    p.setdefault("fornecedor_whatsapp", "")
    p.setdefault("codigo_fornecedor", "")
    p.setdefault("ean", "")
    p.setdefault("ncm", "")
    try:
        p["estoque_meta"] = max(0, int(p["estoque_meta"]))
    except (TypeError, ValueError):
        p["estoque_meta"] = 0
    try:
        p["unidades_por_caixa"] = max(1, int(p["unidades_por_caixa"]))
    except (TypeError, ValueError):
        p["unidades_por_caixa"] = 1
    p["fornecedor"] = str(p.get("fornecedor") or "").strip()[:80]
    p["fornecedor_whatsapp"] = re.sub(
        r"\D", "", str(p.get("fornecedor_whatsapp") or ""))[:13]
    return p


def _pedido_aguardando_pagamento(pedido):
    if pedido.get("status") == "cancelado":
        return False
    if pedido.get("estoque_baixado"):
        return False
    return pedido.get("pagamento_status") in ("aguardando", "pendente")


def estoque_reservado(produto_id, pedidos=None):
    if pedidos is None:
        pedidos = store.listar_pedidos()
    reservado = 0
    for pedido in pedidos:
        if _pedido_aguardando_pagamento(pedido):
            for item in pedido.get("itens") or []:
                if str(item.get("produto_id") or "") == str(produto_id):
                    reservado += int(item.get("quantidade") or 0)
    return reservado


def estoque_disponivel(produto, pedidos=None):
    """Unidades livres: estoque menos reservado aguardando pagamento.
    None = produto sem controle de estoque."""
    if not parse_bool(produto.get("controla_estoque"), True):
        return None
    return int(produto.get("quantidade") or 0) - estoque_reservado(
        produto["id"], pedidos)


def _estoque_baixado(pedido):
    # Pedidos antigos (antes da padronização) baixavam na criação.
    if "estoque_baixado" in pedido:
        return bool(pedido.get("estoque_baixado"))
    return pedido.get("status") != "cancelado"


def baixar_estoque_pedido(pedido):
    """Baixa uma vez só, quando o pagamento é confirmado."""
    if _estoque_baixado(pedido) and "estoque_baixado" in pedido:
        return
    if "estoque_baixado" not in pedido:
        pedido["estoque_baixado"] = True  # legado: já tinha baixado
        return
    for item in pedido.get("itens") or []:
        if item.get("produto_id"):
            produto = store.obter_produto(str(item["produto_id"]))
            if produto and parse_bool(produto.get("controla_estoque"), True):
                store.ajustar_estoque(
                    produto["id"],
                    int(produto.get("quantidade") or 0) - int(item.get("quantidade") or 0))
    pedido["estoque_baixado"] = True
    pedido["estoque_devolvido"] = False


def devolver_estoque_pedido(pedido):
    """Cancelou depois de pago e antes de entregar: volta pro estoque.
    Se ainda aguardava pagamento, só libera a reserva (nada a devolver)."""
    if not _estoque_baixado(pedido) or pedido.get("estoque_devolvido"):
        return
    for item in pedido.get("itens") or []:
        if item.get("produto_id"):
            produto = store.obter_produto(str(item["produto_id"]))
            if produto and parse_bool(produto.get("controla_estoque"), True):
                store.ajustar_estoque(
                    produto["id"],
                    int(produto.get("quantidade") or 0) + int(item.get("quantidade") or 0))
    pedido["estoque_devolvido"] = True


def _confirmar_pagamento(pedido, confirmado_por):
    """Marca pago (uma vez) e baixa o estoque. Não persiste o pedido:
    quem chama salva com store.atualizar_pedido."""
    if pedido.get("pagamento_status") == "aprovado":
        baixar_estoque_pedido(pedido)
        return pedido
    pag = dict(pedido.get("pagamento") or {})
    pag["status"] = "confirmado"
    if not pag.get("confirmado_em"):
        pag["confirmado_em"] = datetime.now(timezone.utc).isoformat()
    pag["confirmado_por"] = confirmado_por
    pedido["pagamento"] = pag
    pedido["pagamento_status"] = "aprovado"
    baixar_estoque_pedido(pedido)
    return pedido


def _campos_pedido_salvar(pedido):
    return {"pagamento": pedido.get("pagamento"),
            "pagamento_status": pedido.get("pagamento_status"),
            "estoque_baixado": pedido.get("estoque_baixado"),
            "estoque_devolvido": pedido.get("estoque_devolvido")}

def _imagem_url(produto):
    if not produto or not produto.get("imagem_base64"):
        return None
    versao = str(produto.get("atualizado_em") or "").replace(":", "").replace("-", "")
    return f"/api/produtos/{produto['id']}/imagem?v={versao}"


def _calculos(produto):
    preco = round(parse_valor(produto.get("preco")), 2)
    custo = round(parse_valor(produto.get("custo")), 2)
    qtd = int(produto.get("quantidade") or 0)
    lucro_un = round(preco - custo, 2)
    return {
        # quanto tem que pagar na compra dessa quantidade
        "pagar_compra": round(custo * qtd, 2),
        "lucro_unidade": lucro_un,
        "margem_percentual": round(lucro_un / preco * 100, 2) if preco else 0.0,
        "markup_percentual": round(lucro_un / custo * 100, 2) if custo else 0.0,
        "valor_estoque_custo": round(custo * qtd, 2),
        "valor_estoque_venda": round(preco * qtd, 2),
        "lucro_potencial": round(lucro_un * qtd, 2),
    }


def _visao_estoque(produto, pedidos=None):
    produto = _campos_estoque(produto)
    p = {k: v for k, v in produto.items() if k != "imagem_base64"}
    p.setdefault("descricao", "")
    p["custo"] = round(parse_valor(p.get("custo")), 2)
    p.setdefault("ativo", True)
    p["imagem_url"] = _imagem_url(produto) or "/static/img/capa.jpg"
    p["tem_imagem"] = bool(produto.get("imagem_base64"))
    disponivel = estoque_disponivel(produto, pedidos)
    p["estoque_reservado"] = (int(p.get("quantidade") or 0) - disponivel
                              if disponivel is not None else 0)
    p["estoque_disponivel"] = disponivel
    p["esgotado"] = bool(disponivel is not None and disponivel <= 0)
    p["estoque_baixo"] = bool(
        disponivel is not None and not p["esgotado"]
        and disponivel <= int(p.get("estoque_minimo") or 0))
    p["caixas_aproximadas"] = (
        round(int(p.get("quantidade") or 0) / p["unidades_por_caixa"], 1)
        if p["unidades_por_caixa"] > 1 else None)
    p["calculos"] = _calculos(produto)
    return p


def _visao_publica(produto, pedidos=None):
    qtd = int(produto.get("quantidade") or 0)
    controla = parse_bool(produto.get("controla_estoque"), True)
    disponivel = estoque_disponivel(produto, pedidos)
    return {
        "id": produto["id"],
        "nome": produto.get("nome") or "",
        "categoria": produto.get("categoria") or "Geral",
        "descricao": produto.get("descricao") or "",
        "preco": round(parse_valor(produto.get("preco")), 2),
        "quantidade": qtd,
        "estoque_disponivel": disponivel,
        "controla_estoque": controla,
        "esgotado": bool(disponivel is not None and disponivel <= 0),
        "ativo": parse_bool(produto.get("ativo"), True),
        # None = sem foto cadastrada: o cardápio mantém a foto que já tem
        # (itens antigos) ou usa a imagem padrão (produto novo).
        "imagem_url": _imagem_url(produto),
    }


def _dados_produto():
    if request.files or request.form:
        campos = ("nome", "categoria", "descricao", "preco", "custo",
                   "quantidade", "estoque_minimo", "estoque_meta",
                   "unidades_por_caixa", "embalagem", "fornecedor",
                   "fornecedor_whatsapp", "codigo_fornecedor", "ean", "ncm",
                   "controla_estoque", "ativo")
        return {k: request.form.get(k) for k in campos
                if request.form.get(k) is not None}
    return request.get_json(silent=True) or {}


@app.route("/api/produtos", methods=["GET"])
def api_listar_produtos():
    pedidos = store.listar_pedidos()
    produtos = [_visao_estoque(p, pedidos) for p in store.listar_produtos()]
    resumo = {
        "total_investido": round(sum(p["calculos"]["valor_estoque_custo"]
                                      for p in produtos), 2),
        "valor_total_venda": round(sum(p["calculos"]["valor_estoque_venda"]
                                        for p in produtos), 2),
        "lucro_potencial_total": round(sum(p["calculos"]["lucro_potencial"]
                                            for p in produtos), 2),
    }
    return jsonify({"ok": True, "modo": store.modo,
                    "produtos": produtos, "resumo": resumo})


@app.route("/api/cardapio/produtos", methods=["GET"])
def api_cardapio_produtos():
    """Produtos para o cardápio do cliente (sem custo/lucro)."""
    pedidos = store.listar_pedidos()
    return jsonify({"ok": True, "produtos": [
        _visao_publica(p, pedidos) for p in store.listar_produtos()]})


@app.route("/api/produtos", methods=["POST"])
def api_criar_produto():
    dados = _dados_produto()
    if not (dados.get("nome") or "").strip():
        return erro("Informe o nome do produto.")
    if store.produto_por_nome(dados["nome"]):
        return erro("Já existe um produto com esse nome no estoque. "
                    "Edite o existente para atualizar preço, foto e custo.", 409)
    try:
        imagem_base64, imagem_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if imagem_base64:
        dados["imagem_base64"] = imagem_base64
        dados["imagem_tipo"] = imagem_tipo
    try:
        produto = store.criar_produto(dados)
    except (TypeError, ValueError):
        return erro("Preço/custo/quantidade inválidos.")
    return jsonify({"ok": True, "produto": _visao_estoque(produto)}), 201


@app.route("/api/produtos/<produto_id>", methods=["PUT", "PATCH"])
def api_editar_produto(produto_id):
    if not store.obter_produto(produto_id):
        return erro("Produto não encontrado.", 404)
    dados = _dados_produto()
    outro = store.produto_por_nome(dados.get("nome") or "")
    if outro and outro["id"] != produto_id:
        return erro("Já existe outro produto com esse nome no estoque.", 409)
    try:
        imagem_base64, imagem_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if imagem_base64:
        dados["imagem_base64"] = imagem_base64
        dados["imagem_tipo"] = imagem_tipo
    try:
        produto = store.atualizar_produto(produto_id, dados)
    except (TypeError, ValueError):
        return erro("Preço/custo/quantidade inválidos.")
    return jsonify({"ok": True, "produto": _visao_estoque(produto)})


@app.route("/api/produtos/<produto_id>/imagem", methods=["GET", "POST", "PUT"])
def api_imagem_produto(produto_id):
    produto = store.obter_produto(produto_id)
    if not produto:
        return erro("Produto não encontrado.", 404)
    if request.method in ("POST", "PUT"):
        try:
            imagem_base64, imagem_tipo = _ler_foto_enviada()
        except ValueError as exc:
            return erro(str(exc))
        if not imagem_base64:
            return erro("Envie a imagem do produto (jpg, png ou webp).")
        atualizado = store.atualizar_produto(produto_id, {
            "imagem_base64": imagem_base64, "imagem_tipo": imagem_tipo})
        return jsonify({"ok": True, "produto": _visao_estoque(atualizado)})
    if not produto.get("imagem_base64"):
        return redirect("/static/img/capa.jpg")
    return Response(base64.b64decode(produto["imagem_base64"]),
                    mimetype=produto.get("imagem_tipo") or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.route("/api/produtos/<produto_id>", methods=["DELETE"])
def api_excluir_produto(produto_id):
    if not store.excluir_produto(produto_id):
        return erro("Produto não encontrado.", 404)
    return jsonify({"ok": True})


@app.route("/api/produtos/<produto_id>/estoque", methods=["POST"])
def api_ajustar_estoque(produto_id):
    """Entrada/saída manual e entrada por caixa/fardo.
    {"acao": "entrada"|"saida"|"ajuste"|"caixa", "quantidade": N} ou
    {"tipo": "caixa"|"unidades"|"ajuste", "quantidade": N,
     "unidades_por_caixa": 12, "embalagem": "Lata — caixa com 12"}.
    Caixa: quantidade de caixas × unidades por caixa (configurável)."""
    produto = store.obter_produto(produto_id)
    if not produto:
        return erro("Produto não encontrado.", 404)
    produto = _campos_estoque(produto)
    dados = request.get_json(silent=True) or {}
    acao = str(dados.get("acao") or dados.get("tipo") or "").lower()
    try:
        qtd = int(dados.get("quantidade"))
    except (TypeError, ValueError):
        return erro("Informe a quantidade (número inteiro).")
    campos = {}
    if dados.get("unidades_por_caixa") is not None:
        try:
            campos["unidades_por_caixa"] = max(1, int(dados["unidades_por_caixa"]))
        except (TypeError, ValueError):
            return erro("Unidades por caixa inválidas.")
        produto["unidades_por_caixa"] = campos["unidades_por_caixa"]
    if dados.get("embalagem"):
        campos["embalagem"] = str(dados["embalagem"])
    antes = int(produto.get("quantidade") or 0)
    if acao == "caixa":
        if qtd <= 0:
            return erro("Informe quantas caixas/fardos entraram (1, 2, 3...).")
        nova = antes + qtd * produto["unidades_por_caixa"]
        movimento = (f"entraram {qtd} caixa(s) de "
                     f"{produto['unidades_por_caixa']} = "
                     f"+{qtd * produto['unidades_por_caixa']} unidades")
    elif acao in ("entrada", "unidades"):
        if acao == "unidades" and qtd == 0:
            return erro("Informe quantas unidades entraram ou saíram.")
        nova = antes + qtd
        movimento = f"{qtd:+d} unidade(s)"
    elif acao == "saida":
        nova = antes - qtd
        movimento = f"-{qtd} unidade(s)"
    elif acao == "ajuste":
        nova = qtd
        movimento = f"contagem ajustada para {qtd} unidades"
    else:
        return erro("Ação inválida: use caixa, entrada, saida ou ajuste.")
    if nova < 0:
        return erro(f"Estoque não pode ficar negativo: {produto['nome']} tem "
                    f"{antes} unidade(s).", 409)
    campos["quantidade"] = nova
    campos["controla_estoque"] = True
    atualizado = store.atualizar_produto(produto_id, campos)
    return jsonify({"ok": True, "produto": _visao_estoque(atualizado),
                    "antes": antes, "movimento": movimento,
                    "mensagem": f"{produto['nome']}: {movimento}. "
                                f"Estoque agora: {nova} unidades."})


# --------------------------------------------------------------------------
# API — nota fiscal de entrada (XML NF-e ou PDF DANFE) no estoque
# Fluxo: preview (lê e NÃO mexe em nada) -> conferência na tela ->
# confirmar (soma estoque, atualiza custo, guarda a compra e o arquivo).
# O arquivo fica guardado no banco em base64, igual às fotos dos produtos
# (padrão que este sistema já usa; nenhuma credencial nova).
# --------------------------------------------------------------------------
NOTA_MAX_BYTES = 8 * 1024 * 1024


def _local(tag):
    return str(tag).rsplit("}", 1)[-1]


def _filho(elem, nome):
    if elem is None:
        return None
    for filho in elem:
        if _local(filho.tag) == nome:
            return filho
    return None


def _texto_filho(elem, nome):
    filho = _filho(elem, nome)
    return (filho.text or "").strip() if filho is not None else ""


def _achar(elem, nome):
    if elem is None:
        return None
    for no in elem.iter():
        if _local(no.tag) == nome:
            return no
    return None


def _num_nota(texto):
    try:
        return float(str(texto or "0").replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def _item_nota(nome, codigo="", ean="", ncm="", quantidade=0, unidade="",
               custo=0.0, total=0.0):
    ean = re.sub(r"\D", "", str(ean or ""))
    return {
        "nome": str(nome or "").strip()[:120],
        "codigo": str(codigo or "").strip()[:60],
        "ean": ean if len(ean) in (8, 12, 13, 14) else "",
        "ncm": re.sub(r"\D", "", str(ncm or ""))[:8],
        "quantidade": quantidade,
        "unidade": str(unidade or "").strip()[:10],
        "custo": round(float(custo or 0), 4),
        "total": round(float(total or 0), 2),
    }


def _parse_nfe_xml(bruto):
    cabeca = bruto[:4096].upper()
    if b"<!DOCTYPE" in cabeca or b"<!ENTITY" in bruto[:65536].upper():
        raise ValueError("XML com DOCTYPE/ENTITY não é aceito. Envie o XML "
                         "original da NF-e (arquivo .xml da nota).")
    try:
        raiz = ET.fromstring(bruto)
    except ET.ParseError:
        raise ValueError("Não consegui ler esse XML. Confira se é o XML da "
                         "NF-e (não é foto nem PDF renomeado).")
    inf = _achar(raiz, "infNFe")
    if inf is None:
        raise ValueError("Esse XML não parece ser de NF-e (não achei infNFe). "
                         "Envie o XML da nota de compra.")
    chave = re.sub(r"\D", "", inf.get("Id") or "")
    if len(chave) != 44:
        chave_el = _achar(raiz, "chNFe")
        chave = re.sub(r"\D", "", (chave_el.text or "") if chave_el is not None else "")
    ide = _filho(inf, "ide")
    emit = _filho(inf, "emit")
    total_el = _achar(inf, "ICMSTot")
    itens = []
    for det in inf:
        if _local(det.tag) != "det":
            continue
        prod = _filho(det, "prod")
        if prod is None:
            continue
        ean = _texto_filho(prod, "cEAN")
        if not re.sub(r"\D", "", ean):
            ean = _texto_filho(prod, "cEANTrib")
        qtd = _num_nota(_texto_filho(prod, "qCom"))
        itens.append(_item_nota(
            _texto_filho(prod, "xProd"),
            codigo=_texto_filho(prod, "cProd"), ean=ean,
            ncm=_texto_filho(prod, "NCM"),
            quantidade=int(qtd) if qtd == int(qtd) else qtd,
            unidade=_texto_filho(prod, "uCom"),
            custo=_num_nota(_texto_filho(prod, "vUnCom")),
            total=_num_nota(_texto_filho(prod, "vProd"))))
    if not itens:
        raise ValueError("XML de NF-e sem itens (det/prod). Confira o arquivo.")
    data = (_texto_filho(ide, "dhEmi") or _texto_filho(ide, "dEmi"))[:10]
    return {
        "tipo": "xml", "precisa_conferencia": False,
        "fornecedor": _texto_filho(emit, "xNome")[:80],
        "cnpj_fornecedor": re.sub(r"\D", "", _texto_filho(emit, "CNPJ")),
        "chave": chave if len(chave) == 44 else "",
        "numero": _texto_filho(ide, "nNF"),
        "data": data,
        "total": round(_num_nota(_texto_filho(total_el, "vNF")), 2),
        "itens": itens, "avisos": [],
    }


def _extrair_texto_pdf(bruto):
    """Texto do PDF: pypdf se instalado; senão, leitura simples dos fluxos
    FlateDecode (Tj/TJ), que cobre DANFE comum gerado por sistema."""
    try:
        from pypdf import PdfReader
        leitor = PdfReader(io.BytesIO(bruto))
        texto = "\n".join((pg.extract_text() or "") for pg in leitor.pages)
        if texto.strip():
            return texto
    except Exception:
        pass
    partes = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", bruto, re.S):
        dados = m.group(1)
        try:
            dados = zlib.decompress(dados)
        except Exception:
            pass
        for t in re.findall(rb"\((?:\\.|[^\\()])*\)\s*Tj", dados):
            partes.append(t)
        for arr in re.findall(rb"\[(.*?)\]\s*TJ", dados, re.S):
            partes.extend(re.findall(rb"\((?:\\.|[^\\()])*\)", arr))
    textos = []
    for t in partes:
        interno = t[1:t.rfind(b")")] if b")" in t else t
        interno = interno.replace(b"\\(", b"(").replace(b"\\)", b")") \
                         .replace(b"\\\\", b"\\")
        textos.append(interno.decode("latin-1", "replace"))
    return "\n".join(textos)


def _parse_danfe_pdf(bruto):
    if not bruto.startswith(b"%PDF"):
        raise ValueError("Esse arquivo não é um PDF válido. Envie o PDF do "
                         "DANFE ou o XML da NF-e.")
    texto = _extrair_texto_pdf(bruto)
    if not texto.strip():
        raise ValueError("Não consegui ler texto desse PDF (pode ser foto/"
                         "digitalização). Envie o XML da NF-e, que lê certinho, "
                         "ou cadastre os itens na mão na conferência.")
    avisos = ["PDF (DANFE): leitura automática é tentativa — confira cada "
              "item, quantidade e custo antes de confirmar."]
    digitos = re.sub(r"\D", "", texto)
    chave = ""
    m = re.search(r"\b(?:\d{4}[ ]?){10}\d{4}\b", texto)
    if m:
        chave = re.sub(r"\D", "", m.group(0))
    if len(chave) != 44:
        m = re.search(r"\d{44}", digitos)
        chave = m.group(0) if m else ""
    numero = ""
    m = re.search(r"(?:N[ºo°.]?\s*|N[ÚU]MERO[:\s]*|NF-?e\s*(?:n[ºo°.]?)?\s*)"
                  r"(\d{1,9})\b", texto, re.I)
    if m:
        numero = m.group(1).lstrip("0") or m.group(1)
    if not numero and len(chave) == 44:
        numero = str(int(chave[25:34]))
    data = ""
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", texto)
    if m:
        data = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    cnpj = ""
    m = re.search(r"(\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2})", texto)
    if m:
        cnpj = re.sub(r"\D", "", m.group(1))
    fornecedor = ""
    linhas = [ln.strip() for ln in texto.splitlines() if ln.strip()]
    for i, ln in enumerate(linhas):
        if cnpj and re.sub(r"\D", "", ln) == cnpj and i > 0:
            cand = linhas[i - 1]
            if len(cand) >= 3 and not re.search(r"DANFE|NF-?e|DOCUMENTO", cand, re.I):
                fornecedor = cand[:80]
            break
    total = 0.0
    m = re.search(r"VALOR TOTAL DA NOTA[^\d]*([\d.]+,\d{2})", texto, re.I)
    if m:
        total = round(parse_valor(m.group(1)), 2)
    itens = []
    padrao = re.compile(
        r"^(?P<codigo>\S+)\s+(?P<nome>.+?)\s+(?P<ncm>\d{8})\s+"
        r"(?:\d{3}\s+)?(?:\d{4}\s+)?(?P<un>[A-Za-z]{1,6})\s+"
        r"(?P<qtd>[\d.]+,\d+)\s+(?P<vun>[\d.]+,\d+)\s+(?P<vtot>[\d.]+,\d{2})\b")
    for ln in linhas:
        mm = padrao.match(ln)
        if not mm:
            continue
        qtd = parse_valor(mm.group("qtd"))
        itens.append(_item_nota(
            mm.group("nome"), codigo=mm.group("codigo"), ncm=mm.group("ncm"),
            quantidade=int(qtd) if qtd == int(qtd) else qtd,
            unidade=mm.group("un").upper(),
            custo=parse_valor(mm.group("vun")),
            total=parse_valor(mm.group("vtot"))))
    if not itens:
        avisos.append("Não reconheci os itens desse DANFE automaticamente. "
                      "Adicione os itens na conferência abaixo (nome, "
                      "quantidade e custo) ou envie o XML da NF-e.")
    return {
        "tipo": "pdf", "precisa_conferencia": True,
        "fornecedor": fornecedor, "cnpj_fornecedor": cnpj,
        "chave": chave if len(chave) == 44 else "",
        "numero": numero, "data": data, "total": total,
        "itens": itens, "avisos": avisos,
    }


def _ler_arquivo_nota(bruto, nome_arquivo):
    nome = str(nome_arquivo or "").strip()
    if not bruto:
        raise ValueError("Arquivo vazio. Escolha o XML da NF-e ou o PDF do DANFE.")
    if len(bruto) > NOTA_MAX_BYTES:
        raise ValueError("Arquivo muito grande (máx. 8 MB).")
    if bruto.startswith(b"%PDF") or nome.lower().endswith(".pdf"):
        nota = _parse_danfe_pdf(bruto)
    elif nome.lower().endswith(".xml") or bruto.lstrip()[:1] == b"<":
        nota = _parse_nfe_xml(bruto)
    else:
        raise ValueError("Formato não aceito: envie o XML da NF-e (.xml) ou o "
                         "PDF do DANFE (.pdf).")
    nota["arquivo_nome"] = nome[:120] or (
        "nota.pdf" if nota["tipo"] == "pdf" else "nota.xml")
    nota["arquivo_sha256"] = hashlib.sha256(bruto).hexdigest()
    nota["chave_duplicidade"] = (
        f"nfe:{nota['chave']}" if nota.get("chave")
        else f"arquivo:{nota['arquivo_sha256']}")
    return nota


def _sugerir_produto(item, produtos):
    """Casa item da nota com produto existente: EAN > código > nome igual."""
    for p in produtos:
        if item.get("ean") and str(p.get("ean") or "") == item["ean"]:
            return p["id"], "mesmo código de barras (EAN)"
    for p in produtos:
        if item.get("codigo") and str(p.get("codigo_fornecedor") or "") == item["codigo"]:
            return p["id"], "mesmo código do fornecedor"
    nome_norm = _chave_fornecedor(item.get("nome"))
    for p in produtos:
        if nome_norm and _chave_fornecedor(p.get("nome")) == nome_norm:
            return p["id"], "mesmo nome"
    return None, ""


@app.route("/api/nota-entrada/preview", methods=["POST"])
def api_nota_entrada_preview():
    """Lê a nota e devolve pra conferência. NÃO mexe no estoque."""
    arquivo = request.files.get("arquivo") or request.files.get("nota")
    if arquivo is None or not arquivo.filename:
        return erro("Escolha o arquivo da nota (XML da NF-e ou PDF do DANFE).")
    bruto = arquivo.read()
    try:
        nota = _ler_arquivo_nota(bruto, arquivo.filename)
    except ValueError as exc:
        return erro(str(exc))
    produtos = [_campos_estoque(p) for p in store.listar_produtos()]
    for item in nota["itens"]:
        sugerido, motivo = _sugerir_produto(item, produtos)
        item["produto_sugerido_id"] = sugerido
        item["sugestao_motivo"] = motivo
        if isinstance(item["quantidade"], float):
            nota["avisos"].append(
                f"“{item['nome']}” veio com quantidade fracionada "
                f"({item['quantidade']} {item['unidade']}). O estoque é em "
                "unidades inteiras: ajuste a quantidade na conferência.")
    duplicada = store.buscar_nota_entrada(nota["chave_duplicidade"])
    nota["duplicada"] = bool(duplicada)
    if duplicada:
        nota["avisos"].append(
            "⚠️ Essa nota já foi lançada antes"
            + (f" em {str(duplicada.get('criado_em') or '')[:10]}" if duplicada.get("criado_em") else "")
            + ". Se confirmar de novo, o estoque soma outra vez.")
    nota["arquivo_base64"] = base64.b64encode(bruto).decode("ascii")
    return jsonify({"ok": True, "nota": nota,
                    "produtos": [_visao_estoque(p) for p in produtos]})


@app.route("/api/nota-entrada/confirmar", methods=["POST"])
def api_nota_entrada_confirmar():
    """Confirma a conferência: soma estoque, atualiza custo, cria produto
    novo (preço de venda informado pelo dono, sem margem inventada),
    guarda a compra e o arquivo da nota."""
    dados = request.get_json(silent=True) or {}
    try:
        bruto = base64.b64decode(dados.get("arquivo_base64") or "",
                                 validate=True)
    except Exception:
        return erro("Arquivo da nota inválido. Envie a nota de novo.")
    try:
        nota = _ler_arquivo_nota(bruto, dados.get("arquivo_nome") or "")
    except ValueError as exc:
        return erro(str(exc))
    duplicada = store.buscar_nota_entrada(nota["chave_duplicidade"])
    if duplicada and not parse_bool(dados.get("confirmar_duplicada"), False):
        return jsonify({
            "ok": False, "duplicada": True,
            "erro": "Essa nota já foi lançada antes. Confirmar de novo soma "
                    "o estoque outra vez. Quer lançar mesmo assim?"}), 409
    itens_brutos = [i for i in (dados.get("itens") or [])
                    if parse_bool(i.get("incluir"), True)]
    if not itens_brutos:
        return erro("Nenhum item marcado pra entrar. Marque pelo menos um.")
    planejados = []
    nomes_novos = set()
    for item in itens_brutos:
        nome = str(item.get("nome") or "").strip()
        if not nome:
            return erro("Item sem nome na conferência. Preencha ou desmarque.")
        try:
            qtd_bruta = float(str(item.get("quantidade")).replace(",", "."))
        except (TypeError, ValueError):
            return erro(f"Quantidade inválida para “{nome}”.")
        if qtd_bruta != int(qtd_bruta) or qtd_bruta <= 0:
            return erro(f"Quantidade de “{nome}” precisa ser unidade inteira "
                        "maior que zero (o estoque é em unidades).")
        qtd = int(qtd_bruta)
        try:
            custo = round(parse_valor(item.get("custo")), 2)
            preco = parse_valor(item.get("preco_venda")) \
                if str(item.get("preco_venda") or "").strip() else None
        except (TypeError, ValueError):
            return erro(f"Custo/preço inválidos para “{nome}”.")
        if custo < 0 or (preco is not None and preco <= 0):
            return erro(f"Custo/preço inválidos para “{nome}”.")
        destino = str(item.get("produto_id") or "novo")
        if destino == "novo":
            if preco is None:
                return erro(f"Informe o preço de venda de “{nome}” (produto "
                            "novo). Não invento margem: o preço é você quem põe.")
            if nome.lower() in nomes_novos or store.produto_por_nome(nome):
                return erro(f"Já existe produto “{nome}”. Case com o existente "
                            "na conferência em vez de criar outro.", 409)
            nomes_novos.add(nome.lower())
            planejados.append({"novo": True, "nome": nome, "quantidade": qtd,
                               "custo": custo, "preco": round(preco, 2),
                               "categoria": str(item.get("categoria") or "Geral").strip() or "Geral",
                               "item": item})
        else:
            produto = store.obter_produto(destino)
            if not produto:
                return erro(f"O produto escolhido pra “{nome}” não existe mais. "
                            "Confira de novo.", 404)
            planejados.append({"novo": False, "produto": _campos_estoque(produto),
                               "nome": produto["nome"], "quantidade": qtd,
                               "custo": custo,
                               "preco": round(preco, 2) if preco is not None else None,
                               "item": item})
    registro = {
        "chave_duplicidade": nota["chave_duplicidade"],
        "tipo": nota["tipo"], "fornecedor": nota["fornecedor"],
        "cnpj_fornecedor": nota["cnpj_fornecedor"], "chave": nota["chave"],
        "numero": nota["numero"], "data": nota["data"], "total": nota["total"],
        "arquivo_nome": nota["arquivo_nome"],
        "arquivo_sha256": nota["arquivo_sha256"],
        "arquivo_base64": base64.b64encode(bruto).decode("ascii"),
        "arquivo_tipo": "application/pdf" if nota["tipo"] == "pdf"
                        else "application/xml",
        "duplicada_confirmada": bool(duplicada),
        "itens": [{"nome": pl["nome"], "quantidade": pl["quantidade"],
                   "custo": pl["custo"], "novo": pl["novo"]}
                  for pl in planejados],
    }
    nota_salva = store.registrar_nota_entrada(registro)
    store.registrar_compra_estoque(
        f"nota:{nota_salva['id']}",
        {"criado_em": nota_salva["criado_em"], "origem": "nota_fiscal",
         "fornecedor": nota["fornecedor"], "numero": nota["numero"],
         "chave": nota["chave"], "total": nota["total"],
         "itens": registro["itens"]})
    atualizados, sem_imagem = [], []
    for pl in planejados:
        item = pl["item"]
        codigos = {"codigo_fornecedor": str(item.get("codigo") or "")[:60],
                   "ean": re.sub(r"\D", "", str(item.get("ean") or ""))[:14],
                   "ncm": re.sub(r"\D", "", str(item.get("ncm") or ""))[:8]}
        if pl["novo"]:
            produto = store.criar_produto({
                "nome": pl["nome"], "categoria": pl["categoria"],
                "preco": pl["preco"], "custo": pl["custo"],
                "quantidade": pl["quantidade"],
                "fornecedor": nota["fornecedor"], "controla_estoque": True,
                "ativo": True, **codigos})
            acao = "criado"
        else:
            produto = pl["produto"]
            campos = {"quantidade": int(produto.get("quantidade") or 0) + pl["quantidade"],
                      "custo": pl["custo"], "controla_estoque": True}
            if pl["preco"] is not None:
                campos["preco"] = pl["preco"]
            if not produto.get("fornecedor") and nota["fornecedor"]:
                campos["fornecedor"] = nota["fornecedor"]
            for k, v in codigos.items():
                if v and not produto.get(k):
                    campos[k] = v
            produto = store.atualizar_produto(produto["id"], campos)
            acao = "atualizado"
        visao = _visao_estoque(produto)
        atualizados.append({"produto_id": produto["id"], "nome": produto["nome"],
                            "acao": acao, "quantidade_somada": pl["quantidade"],
                            "estoque_agora": visao["quantidade"],
                            "custo": pl["custo"], "tem_imagem": visao["tem_imagem"]})
        if not visao["tem_imagem"]:
            sem_imagem.append({"produto_id": produto["id"],
                               "nome": produto["nome"]})
    total_unidades = sum(a["quantidade_somada"] for a in atualizados)
    return jsonify({
        "ok": True, "nota_id": nota_salva["id"],
        "atualizados": atualizados, "sem_imagem": sem_imagem,
        "mensagem": f"✅ Nota lançada: {len(atualizados)} produto(s), "
                    f"{total_unidades} unidades somadas no estoque."})


@app.route("/api/nota-entrada", methods=["GET"])
def api_notas_entrada():
    return jsonify({"ok": True, "notas": store.listar_notas_entrada()})


@app.route("/api/nota-entrada/<nota_id>/arquivo", methods=["GET"])
def api_nota_entrada_arquivo(nota_id):
    nota = store.obter_nota_entrada(nota_id)
    if not nota or not nota.get("arquivo_base64"):
        return erro("Nota/arquivo não encontrado.", 404)
    return Response(
        base64.b64decode(nota["arquivo_base64"]),
        mimetype=nota.get("arquivo_tipo") or "application/octet-stream",
        headers={"Content-Disposition":
                 f'attachment; filename="{nota.get("arquivo_nome") or "nota"}"'})


# --------------------------------------------------------------------------
# API — pedidos
# --------------------------------------------------------------------------
def _normalizar_itens(itens_brutos):
    itens = []
    for bruto in itens_brutos or []:
        nome = (bruto.get("nome") or "").strip()
        if not nome:
            raise ValueError("Cada item precisa de nome.")
        quantidade = int(bruto.get("quantidade") or 1)
        if quantidade < 1:
            raise ValueError(f"Quantidade inválida para {nome}.")
        preco = round(float(bruto.get("preco") or 0), 2)
        adicionais = []
        for ad in bruto.get("adicionais") or []:
            if isinstance(ad, str):
                adicionais.append({"nome": ad, "preco": 0.0})
            else:
                adicionais.append({
                    "nome": (ad.get("nome") or "").strip(),
                    "preco": round(float(ad.get("preco") or 0), 2),
                })
        unitario = preco + sum(a["preco"] for a in adicionais)
        itens.append({
            "produto_id": bruto.get("produto_id"),
            "nome": nome,
            "quantidade": quantidade,
            "preco": preco,
            "adicionais": adicionais,
            "observacao": (bruto.get("observacao") or "").strip(),
            "subtotal": round(unitario * quantidade, 2),
        })
    return itens


@app.route("/api/pedidos", methods=["POST"])
def api_criar_pedido():
    dados = request.get_json(silent=True) or {}
    loja = _config_loja()
    if not loja.get("aberta", True):
        msg = loja.get("mensagem_fechado") or LOJA_PADRAO["mensagem_fechado"]
        horario = (loja.get("horario_texto") or "").strip()
        return erro(f"Loja fechada no momento. {msg}"
                    + (f" Horário: {horario}." if horario else ""), 409)
    # Telefone do cliente é obrigatório nos pedidos novos (contato do
    # caixa/entregador). Pedidos antigos sem telefone só são exibidos,
    # nunca revalidados.
    telefone = normalizar_telefone(dados.get("telefone")
                                   or dados.get("cliente_telefone"))
    if not telefone:
        return erro("Informe um telefone/WhatsApp válido com DDD, "
                    "ex.: (16) 99175-9685.")
    tipo = (dados.get("tipo") or "").lower()
    if tipo not in TIPOS_VALIDOS:
        return erro("Tipo de pedido inválido: use balcao, retirada ou entrega.")
    pagamento = dados.get("pagamento") or {}
    if isinstance(pagamento, str):
        pagamento = {"forma": pagamento}
    forma = (pagamento.get("forma") or "").lower()
    if forma not in PAGAMENTOS_VALIDOS:
        return erro("Forma de pagamento inválida: use pix, cartao, dinheiro "
                    "ou mercadopago.")
    cfg_mp = _config_mp()
    if forma == "mercadopago" and not _mp_configurado(cfg_mp):
        return erro("Mercado Pago não está ativado/configurado no caixa. "
                    "Escolha Pix, cartão ou dinheiro.", 409)
    cfg_pix = _config_pix()
    pix_direto = forma == "pix" and _pix_configurado(cfg_pix)
    # Mercado Pago: tipo escolhido pelo cliente (a taxa do cartão entra
    # no valor dele — gross-up — e é mostrada antes de pagar).
    mp_tipo = str(pagamento.get("mp_tipo") or "").lower() or None
    parcelas = 1
    if forma == "mercadopago":
        if mp_tipo is not None and mp_tipo not in ("pix", "credito", "debito", "boleto"):
            return erro("Tipo de pagamento do Mercado Pago inválido.")
        if mp_tipo and not cfg_mp["metodos"].get(mp_tipo):
            return erro("Esse método está desligado no Mercado Pago do caixa.", 409)
        try:
            parcelas = max(1, min(cfg_mp["parcelas_max"],
                                  int(pagamento.get("parcelas") or 1)))
        except (TypeError, ValueError):
            return erro("Parcelas inválidas.")
    try:
        itens = _normalizar_itens(dados.get("itens"))
    except (TypeError, ValueError) as exc:
        return erro(str(exc))
    if not itens:
        return erro("O pedido precisa de pelo menos um item.")
    if tipo == "entrega" and not (dados.get("endereco") or {}):
        return erro("Pedido de entrega precisa do endereço (com CEP).")

    # Conferência de estoque: vale o DISPONÍVEL (estoque menos o que já
    # está reservado em pedido aguardando pagamento). Zerado = esgotado,
    # não vende. O preço do produto cadastrado é o do servidor.
    necessarios = {}  # produto_id -> (produto, qtd_total)
    pedidos_existentes = store.listar_pedidos()
    for item in itens:
        produto = None
        if item.get("produto_id"):
            produto = store.obter_produto(str(item["produto_id"]))
        if produto is None:
            produto = store.produto_por_nome(item["nome"])
        if produto:
            item["produto_id"] = produto["id"]
            item["preco"] = round(parse_valor(produto.get("preco")), 2)
            unitario = item["preco"] + sum(
                float(a.get("preco") or 0) for a in item.get("adicionais") or [])
            item["subtotal"] = round(unitario * item["quantidade"], 2)
            if parse_bool(produto.get("controla_estoque"), True):
                atual = necessarios.get(produto["id"], (produto, 0))[1]
                necessarios[produto["id"]] = (produto, atual + item["quantidade"])
    for produto, qtd in necessarios.values():
        disponivel = estoque_disponivel(produto, pedidos_existentes)
        if disponivel is not None and disponivel < qtd:
            if disponivel <= 0:
                return erro(f"{produto['nome']} esgotou. Escolha outro item.", 409)
            return erro(
                f"Estoque insuficiente: {produto['nome']} tem "
                f"{disponivel} unidade(s) livre(s) e o pedido pede {qtd}.", 409)

    subtotal = round(sum(i["subtotal"] for i in itens), 2)
    taxa_entrega = round(float(loja.get("taxa_entrega") or 0), 2) if tipo == "entrega" else 0.0
    total = round(subtotal + taxa_entrega, 2)  # valor que o dono recebe
    taxa_percent = (taxa_cartao_percent(cfg_mp, mp_tipo, parcelas)
                    if forma == "mercadopago" and mp_tipo else 0.0)
    try:
        total_cliente = total_com_taxa(total, taxa_percent)
    except ValueError as exc:
        return erro(str(exc))
    pedido = {
        "itens": itens,
        "tipo": tipo,
        "cliente": (dados.get("cliente") or dados.get("nome") or "").strip(),
        "telefone": telefone,
        "mesa": str(dados.get("mesa") or "").strip(),
        "endereco": dados.get("endereco") or {},
        "pagamento": {
            "forma": forma,
            "troco_para": pagamento.get("troco_para"),
            "pix_direto": pix_direto,
            "mp_tipo": mp_tipo if forma == "mercadopago" else None,
            "parcelas": parcelas if forma == "mercadopago" else None,
            "taxa_percent": taxa_percent,
            "taxa_valor": round(total_cliente - total, 2),
            "total_cliente": total_cliente,
            "status": "aguardando",
        },
        "subtotal": subtotal,
        "taxa_entrega": taxa_entrega,
        "tempo_estimado_min": (int(loja.get("tempo_entrega_min") or 90) if tipo == "entrega"
                               else int(loja.get("tempo_retirada_min") or 60)),
        "total": total,
        "status": "novo",
        # Nasce aguardando pagamento (reserva o estoque); a baixa é só
        # quando o pagamento é confirmado (Pix anti-calote, webhook do
        # Mercado Pago ou confirmação no caixa/entrega).
        "pagamento_status": "aguardando",
        "estoque_baixado": False,
        "estoque_devolvido": False,
        "codigo_pix_confirmacao": gerar_codigo_pix() if pix_direto else None,
        "pagamento_mp": ({"preference_id": None, "checkout_url": None,
                          "payment_id": None, "metodo": None,
                          "tipo_metodo": None, "parcelas": None}
                         if forma == "mercadopago" else None),
        # Entrega: código que SÓ o cliente sabe (mostra/fala ao entregador,
        # que digita para confirmar). Balcão/retirada não têm código.
        "codigo_confirmacao": (f"{secrets.randbelow(10000):04d}"
                               if tipo == "entrega" else None),
        "entrega_status": "aguardando" if tipo == "entrega" else None,
        "entregador": {"id": None, "nome": "", "foto_url": None,
                       "veiculo": "", "placa": "",
                       "aceito_em": None, "saiu_em": None,
                       "entregue_em": None, "localizacao": None},
        "acoes_entregador": [],
        # Fila de impressão da notinha: todo pedido nasce pendente, mesmo
        # com o caixa fechado. Ao abrir, o caixa vê a fila e imprime.
        "impressao": {"status": "pendente", "impresso_em": None, "vezes": 0},
    }
    criado = store.criar_pedido(pedido)
    _push_pedido_novo(criado)  # aviso pro dono (thread; sem VAPID, só registra)
    # Sem baixa agora: o pedido aguardando pagamento só RESERVA o estoque.

    if forma == "mercadopago":
        try:
            init_point, pref_id = _criar_checkout_mp(
                criado, cfg_mp, request.url_root)
        except Exception as exc:
            # Pedido fica aguardando pagamento; cliente pode tentar de novo
            # pelo botão "Pagar agora" em Meus pedidos (sem duplicar pedido).
            return jsonify({"ok": True, "pedido": criado,
                            "checkout_url": None,
                            "checkout_erro": str(exc)}), 201
        mp = dict(criado.get("pagamento_mp") or {})
        mp.update({"preference_id": pref_id, "checkout_url": init_point})
        criado = store.atualizar_pedido(
            criado["id"], {"pagamento_mp": mp}) or criado
        return jsonify({"ok": True, "pedido": criado,
                        "checkout_url": init_point}), 201

    if pix_direto:
        copia_e_cola = gerar_pix_copia_e_cola(
            cfg_pix["chave"], cfg_pix.get("nome") or "Hamburgueria",
            cfg_pix.get("cidade") or "BRASIL", total,
            f"APP{criado['numero']}")
        pag = dict(criado.get("pagamento") or {})
        pag["pix_copia_e_cola"] = copia_e_cola
        criado = store.atualizar_pedido(
            criado["id"], {"pagamento": pag}) or criado
        return jsonify({"ok": True, "pedido": criado, "pix": {
            "copia_e_cola": copia_e_cola, "valor": total,
            "qr_url": f"/api/pedidos/{criado['id']}/pix-qr.png",
            "codigo_confirmacao": criado.get("codigo_pix_confirmacao"),
            "instrucao": "Pague no app do seu banco e apresente a tela "
                         "com o código. O dono confirma no caixa depois "
                         "de ver o dinheiro na conta.",
        }}), 201

    return jsonify({"ok": True, "pedido": criado}), 201


@app.route("/api/pedidos/<pedido_id>/pix-qr.png")
def api_pix_qr(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    copia = ((pedido or {}).get("pagamento") or {}).get("pix_copia_e_cola")
    if not copia:
        return erro("QR do Pix não encontrado para este pedido.", 404)
    try:
        return Response(_qr_png(copia), mimetype="image/png")
    except ImportError:
        return erro("Pacote qrcode não instalado no servidor "
                    "(pip install -r requirements.txt). "
                    "Use o Pix copia e cola.", 501)


@app.route("/api/pedidos", methods=["GET"])
def api_listar_pedidos():
    status = request.args.get("status")
    if status and status not in STATUS_VALIDOS:
        return erro(f"Status inválido: use {', '.join(STATUS_VALIDOS)}.")
    return jsonify({"ok": True, "modo": store.modo,
                    "pedidos": store.listar_pedidos(status)})


@app.route("/api/pedidos/<pedido_id>", methods=["GET"])
def api_obter_pedido(pedido_id):
    """Consulta do cliente ao PRÓPRIO pedido (acompanhamento no cardápio).

    Retorna só o necessário para acompanhar: número, status, itens, total,
    tipo, pagamento e horários. Não expõe endereço/cliente nem a lista
    inteira de pedidos (essa é do caixa)."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    return jsonify({"ok": True, "pedido": {
        "id": pedido["id"],
        "numero": pedido.get("numero"),
        "status": pedido.get("status"),
        "itens": pedido.get("itens", []),
        "subtotal": pedido.get("subtotal"),
        "taxa_entrega": pedido.get("taxa_entrega") or 0,
        "tempo_estimado_min": pedido.get("tempo_estimado_min"),
        "total": pedido.get("total"),
        "tipo": pedido.get("tipo"),
        "pagamento": {k: (pedido.get("pagamento") or {}).get(k) for k in
                      ("forma", "troco_para", "pix_direto", "mp_tipo",
                       "parcelas", "taxa_percent", "taxa_valor",
                       "total_cliente", "pix_copia_e_cola", "status",
                       "confirmado_em")},
        "pagamento_status": pedido.get("pagamento_status"),
        "pago": pedido.get("pagamento_status") == "aprovado",
        "codigo_pix_confirmacao": pedido.get("codigo_pix_confirmacao"),
        "pix_qr_url": (f"/api/pedidos/{pedido['id']}/pix-qr.png"
                       if (pedido.get("pagamento") or {}).get("pix_copia_e_cola")
                       else None),
        "pagamento_mp": {k: (pedido.get("pagamento_mp") or {}).get(k)
                         for k in ("metodo", "tipo_metodo", "parcelas",
                                   "status_mp")},
        "criado_em": pedido.get("criado_em"),
        "atualizado_em": pedido.get("atualizado_em") or pedido.get("criado_em"),
        # Acompanhamento da entrega (só o dono do id salvo no aparelho vê
        # o código; a tela do entregador nunca recebe este campo):
        "codigo_confirmacao": pedido.get("codigo_confirmacao"),
        "entrega_status": pedido.get("entrega_status"),
        "entregador_nome": (pedido.get("entregador") or {}).get("nome") or "",
        "entregador_foto_url": (pedido.get("entregador") or {}).get("foto_url"),
        "entregador_localizacao": (pedido.get("entregador") or {}).get("localizacao"),
        "entrega_aceito_em": (pedido.get("entregador") or {}).get("aceito_em"),
        "entrega_saiu_em": (pedido.get("entregador") or {}).get("saiu_em"),
        "entrega_entregue_em": (pedido.get("entregador") or {}).get("entregue_em"),
    }})


@app.route("/api/pedidos/<pedido_id>/confirmar-pagamento", methods=["POST"])
def api_confirmar_pagamento(pedido_id):
    """Caixa confirma que recebeu (baixa o estoque uma vez).
    Pix direto (anti-calote): exige o código DESTE pedido + viu na conta."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    if pedido.get("status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    if pedido.get("pagamento_status") == "aprovado":
        return jsonify({"ok": True, "pedido": pedido,
                        "mensagem": "Este pedido já estava pago."})
    dados = request.get_json(silent=True) or {}
    pag = pedido.get("pagamento") or {}
    if pag.get("pix_direto"):
        codigo = str(dados.get("codigo_confirmacao") or "").strip().upper()
        if not pedido.get("codigo_pix_confirmacao") or \
                codigo != pedido["codigo_pix_confirmacao"]:
            return erro("Código de confirmação não bate com este pedido. "
                        "Confira o valor e o nome no seu banco e o código "
                        "na tela do cliente. Print não é pagamento.", 400)
        if not parse_bool(dados.get("viu_na_conta"), False):
            return erro("Só confirme depois de ver o dinheiro na sua conta.", 400)
        por = "dono_pix"
    elif pag.get("forma") == "mercadopago":
        por = "dono_mercadopago"
    else:
        por = "caixa"
    _confirmar_pagamento(pedido, por)
    atualizado = store.atualizar_pedido(
        pedido_id, _campos_pedido_salvar(pedido)) or pedido
    return jsonify({"ok": True, "pedido": atualizado,
                    "mensagem": f"Pedido #{atualizado.get('numero')} pago ✅"})


@app.route("/api/pedidos/<pedido_id>/status", methods=["PATCH", "PUT", "POST"])
def api_status_pedido(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    dados = request.get_json(silent=True) or {}
    novo_status = (dados.get("status") or "").lower()
    if novo_status not in STATUS_VALIDOS:
        return erro(f"Status inválido: use {', '.join(STATUS_VALIDOS)}.")
    if novo_status == "cancelado" and pedido.get("status") in ("entregue", "finalizado"):
        return erro("Pedido já entregue/finalizado não pode ser cancelado.", 409)
    campos = {}
    if novo_status == "cancelado" and pedido["status"] != "cancelado":
        # Antes de entregar: devolve o que baixou (uma vez) ou só libera
        # a reserva de quem ainda aguardava pagamento.
        devolver_estoque_pedido(pedido)
        campos.update(_campos_pedido_salvar(pedido))
        campos["pagamento_status"] = "cancelado"
        pag = dict(pedido.get("pagamento") or {})
        pag["status"] = "cancelado"
        campos["pagamento"] = pag
        if pedido.get("tipo") == "entrega":
            campos["entrega_status"] = "cancelado"
    if novo_status in ("finalizado", "entregue"):
        pag = pedido.get("pagamento") or {}
        if pedido.get("pagamento_status") != "aprovado":
            if pag.get("pix_direto") or pag.get("forma") == "mercadopago":
                return erro("Pagamento ainda aguardando confirmação: "
                            "confirme o pagamento antes de finalizar.", 409)
            # Dinheiro/cartão no caixa: finalizar = recebeu.
            _confirmar_pagamento(pedido, "caixa_finalizar")
            campos.update(_campos_pedido_salvar(pedido))
    atualizado = store.atualizar_status_pedido(pedido_id, novo_status)
    if campos:
        atualizado = store.atualizar_pedido(pedido_id, campos) or atualizado
    return jsonify({"ok": True, "pedido": atualizado})


# --------------------------------------------------------------------------
# API — entregador
# O entregador digita o NÚMERO do pedido (ex.: 12) ou o id. A resposta
# NUNCA traz codigo_confirmacao: quem sabe o código é o cliente, que
# mostra/fala na entrega; o entregador digita para confirmar.
# --------------------------------------------------------------------------
def _pedido_entregador(codigo):
    codigo = str(codigo or "").strip().lstrip("#")
    pedido = store.obter_pedido_por_numero(codigo) if codigo.isdigit() else None
    return pedido or store.obter_pedido(codigo)


def _visao_entregador(pedido):
    return {
        "id": pedido["id"],
        "numero": pedido.get("numero"),
        "status": pedido.get("status"),
        "entrega_status": pedido.get("entrega_status"),
        "tipo": pedido.get("tipo"),
        "cliente": pedido.get("cliente"),
        "telefone": pedido.get("telefone") or "",
        "endereco": pedido.get("endereco") or {},
        "itens": pedido.get("itens", []),
        "subtotal": pedido.get("subtotal"),
        "taxa_entrega": pedido.get("taxa_entrega") or 0,
        "total": pedido.get("total"),
        "pagamento": pedido.get("pagamento", {}),
        "pagamento_status": pedido.get("pagamento_status"),
        "entregador": pedido.get("entregador") or {},
        "acoes_entregador": pedido.get("acoes_entregador") or [],
        "criado_em": pedido.get("criado_em"),
        "atualizado_em": pedido.get("atualizado_em"),
    }


def _registrar_acao(pedido, acao, entregador):
    agora = datetime.now(timezone.utc).isoformat()
    acoes = list(pedido.get("acoes_entregador") or [])
    acoes.append({"acao": acao, "em": agora,
                  "entregador": (entregador or {}).get("nome") or ""})
    return agora, acoes


@app.route("/api/entregador/pedidos", methods=["GET"])
def api_entregador_lista():
    """Pedidos de entrega aguardando/em andamento (sem código de confirmação)."""
    pedidos = [p for p in store.listar_pedidos()
               if p.get("tipo") == "entrega"
               and p.get("status") not in ("cancelado", "finalizado", "entregue")
               and p.get("entrega_status") in ("aguardando", "aceito", "saiu_para_entrega")]
    return jsonify({"ok": True, "pedidos": [_visao_entregador(p) for p in pedidos]})


@app.route("/api/entregador/pedidos/<codigo>", methods=["GET"])
def api_entregador_buscar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("tipo") != "entrega":
        return erro("Este pedido não é de entrega (é balcão/retirada).", 400)
    return jsonify({"ok": True, "pedido": _visao_entregador(pedido)})


@app.route("/api/entregador/pedidos/<codigo>/aceitar", methods=["POST"])
def api_entregador_aceitar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("tipo") != "entrega":
        return erro("Este pedido não é de entrega.", 400)
    if pedido.get("status") == "cancelado" or pedido.get("entrega_status") == "cancelado":
        return erro("Este pedido foi cancelado.", 409)
    if pedido.get("entrega_status") not in ("aguardando", None):
        return erro("Este pedido já está com um entregador.", 409)
    dados = request.get_json(silent=True) or {}
    entregador = dict(pedido.get("entregador") or {})
    entregador["nome"] = (dados.get("nome") or entregador.get("nome") or "").strip()
    if dados.get("entregador_id"):
        cadastro = store.obter_entregador(str(dados["entregador_id"]))
        if not cadastro:
            return erro("Entregador não encontrado. Faça o cadastro de novo "
                        "na tela do entregador.", 404)
        entregador.update({
            "id": cadastro["id"], "nome": cadastro["nome"],
            "foto_url": _foto_url(cadastro),
            "veiculo": cadastro.get("veiculo") or "",
            "placa": cadastro.get("placa") or "",
        })
    agora, acoes = _registrar_acao(pedido, "aceitou", entregador)
    entregador["aceito_em"] = agora
    atualizado = store.atualizar_pedido(pedido["id"], {
        "entrega_status": "aceito", "entregador": entregador,
        "acoes_entregador": acoes})
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/sair", methods=["POST"])
def api_entregador_sair(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("entrega_status") != "aceito":
        return erro("Primeiro pegue/aceite o pedido, depois marque que saiu.", 409)
    entregador = dict(pedido.get("entregador") or {})
    agora, acoes = _registrar_acao(pedido, "saiu_para_entrega", entregador)
    entregador["saiu_em"] = agora
    campos = {"entrega_status": "saiu_para_entrega", "entregador": entregador,
              "acoes_entregador": acoes}
    if pedido.get("status") in ("novo", "preparando"):
        campos["status"] = "pronto"
    atualizado = store.atualizar_pedido(pedido["id"], campos)
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/localizacao", methods=["POST"])
def api_entregador_localizacao(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    if pedido.get("entrega_status") not in ("aceito", "saiu_para_entrega"):
        return erro("Localização só durante a entrega (pedido aceito/a caminho).", 409)
    dados = request.get_json(silent=True) or {}
    try:
        lat = float(dados["lat"]); lng = float(dados["lng"])
    except (KeyError, TypeError, ValueError):
        return erro("Informe lat e lng válidos.")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return erro("Coordenadas fora do intervalo válido.")
    entregador = dict(pedido.get("entregador") or {})
    entregador["localizacao"] = {
        "lat": lat, "lng": lng,
        "precisao": dados.get("precisao"),
        "atualizado_em": datetime.now(timezone.utc).isoformat(),
    }
    atualizado = store.atualizar_pedido(pedido["id"], {"entregador": entregador})
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})


@app.route("/api/entregador/pedidos/<codigo>/confirmar-entrega", methods=["POST"])
def api_entregador_confirmar(codigo):
    pedido = _pedido_entregador(codigo)
    if not pedido:
        return erro("Pedido não encontrado. Confira o número do pedido.", 404)
    if pedido.get("entrega_status") == "entregue":
        return erro("Esta entrega já foi confirmada.", 409)
    if pedido.get("entrega_status") != "saiu_para_entrega":
        return erro("Marque que saiu para entrega antes de confirmar.", 409)
    dados = request.get_json(silent=True) or {}
    informado = str(dados.get("codigo_confirmacao") or "").strip()
    if not informado or informado != str(pedido.get("codigo_confirmacao") or ""):
        return erro("Código de confirmação incorreto. Peça o código ao cliente "
                    "e digite de novo.", 403)
    pag = pedido.get("pagamento") or {}
    if pedido.get("pagamento_status") != "aprovado" and \
            (pag.get("pix_direto") or pag.get("forma") == "mercadopago"):
        return erro("Pagamento online ainda aguardando confirmação no "
                    "caixa. Peça para o cliente apresentar a tela PAGO "
                    "ou fale com a loja antes de entregar.", 409)
    if pedido.get("pagamento_status") != "aprovado":
        # Dinheiro/cartão na entrega: confirmar a entrega = recebeu.
        _confirmar_pagamento(pedido, "entrega")
    entregador = dict(pedido.get("entregador") or {})
    agora, acoes = _registrar_acao(pedido, "entregou", entregador)
    entregador["entregue_em"] = agora
    campos = {"entrega_status": "entregue", "status": "finalizado",
              "entregador": entregador, "acoes_entregador": acoes}
    campos.update(_campos_pedido_salvar(pedido))
    atualizado = store.atualizar_pedido(pedido["id"], campos)
    return jsonify({"ok": True, "pedido": _visao_entregador(atualizado)})



# --------------------------------------------------------------------------
# API — cadastro do entregador (nome, telefone, veículo/placa e foto)
# --------------------------------------------------------------------------
def _foto_url(entregador):
    if not entregador or not entregador.get("foto_base64"):
        return None
    versao = str(entregador.get("atualizado_em") or "").replace(":", "").replace("-", "")
    return f"/api/entregadores/{entregador['id']}/foto?v={versao}"


def _visao_entregador_cadastro(e):
    """Cadastro sem a foto em base64 (a foto vai pela URL própria)."""
    return {
        "id": e["id"], "nome": e.get("nome") or "",
        "telefone": e.get("telefone") or "",
        "veiculo": e.get("veiculo") or "", "placa": e.get("placa") or "",
        "foto_url": _foto_url(e), "ativo": e.get("ativo", True),
        "criado_em": e.get("criado_em"), "atualizado_em": e.get("atualizado_em"),
    }


def _ler_foto_enviada():
    """Foto vinda como arquivo (multipart) ou base64/data URI (JSON).

    Retorna (base64, tipo) ou (None, None) se não veio foto.
    Levanta ValueError com mensagem amigável se a foto for inválida.
    A tela já redimensiona para ~512px; aqui só validamos tipo/tamanho.
    """
    bruto = None
    arquivo = None
    if request.files:
        arquivo = request.files.get("foto") or request.files.get("imagem")
    if arquivo is not None and arquivo.filename:
        bruto = arquivo.read()
    else:
        dados = request.get_json(silent=True) or {}
        texto = (dados.get("foto_base64") or dados.get("imagem_base64")
                 or dados.get("foto") or dados.get("imagem") or "")
        if texto:
            if "," in texto and texto.strip().startswith("data:"):
                texto = texto.split(",", 1)[1]
            try:
                bruto = base64.b64decode(texto, validate=True)
            except Exception:
                raise ValueError("Foto inválida: envie uma imagem jpg, png ou webp.")
    if not bruto:
        return None, None
    if len(bruto) > 1536 * 1024:
        raise ValueError("Foto muito grande (máx. 1,5 MB). Tire outra ou "
                         "escolha uma imagem menor.")
    if bruto[:3] == b"\xff\xd8\xff":
        tipo = "image/jpeg"
    elif bruto[:8] == b"\x89PNG\r\n\x1a\n":
        tipo = "image/png"
    elif bruto[:4] == b"RIFF" and bruto[8:12] == b"WEBP":
        tipo = "image/webp"
    else:
        raise ValueError("Foto inválida: envie uma imagem jpg, png ou webp.")
    return base64.b64encode(bruto).decode("ascii"), tipo


def _dados_cadastro():
    if request.files or (request.form and request.form.get("nome")):
        return {k: request.form.get(k, "") for k in
                ("nome", "telefone", "veiculo", "placa")}
    dados = request.get_json(silent=True) or {}
    return {k: dados.get(k, "") for k in ("nome", "telefone", "veiculo", "placa")}


@app.route("/api/entregadores", methods=["GET"])
def api_listar_entregadores():
    return jsonify({"ok": True, "entregadores": [
        _visao_entregador_cadastro(e) for e in store.listar_entregadores()]})


@app.route("/api/entregadores", methods=["POST"])
def api_criar_entregador():
    dados = _dados_cadastro()
    if not (dados.get("nome") or "").strip():
        return erro("Informe o nome do entregador.")
    try:
        foto_base64, foto_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    dados["foto_base64"] = foto_base64
    dados["foto_tipo"] = foto_tipo
    criado = store.criar_entregador(dados)
    return jsonify({"ok": True,
                    "entregador": _visao_entregador_cadastro(criado)}), 201


@app.route("/api/entregadores/<entregador_id>", methods=["GET"])
def api_obter_entregador(entregador_id):
    e = store.obter_entregador(entregador_id)
    if not e:
        return erro("Entregador não encontrado.", 404)
    return jsonify({"ok": True, "entregador": _visao_entregador_cadastro(e)})


@app.route("/api/entregadores/<entregador_id>", methods=["PUT", "PATCH"])
def api_editar_entregador(entregador_id):
    if not store.obter_entregador(entregador_id):
        return erro("Entregador não encontrado.", 404)
    dados = {k: v for k, v in _dados_cadastro().items() if str(v).strip()}
    if "nome" in dados and not dados["nome"].strip():
        return erro("Informe o nome do entregador.")
    try:
        foto_base64, foto_tipo = _ler_foto_enviada()
    except ValueError as exc:
        return erro(str(exc))
    if foto_base64:
        dados["foto_base64"] = foto_base64
        dados["foto_tipo"] = foto_tipo
    atualizado = store.atualizar_entregador(entregador_id, dados)
    return jsonify({"ok": True,
                    "entregador": _visao_entregador_cadastro(atualizado)})


@app.route("/api/entregadores/<entregador_id>/foto", methods=["GET", "POST", "PUT"])
def api_foto_entregador(entregador_id):
    e = store.obter_entregador(entregador_id)
    if not e:
        return erro("Entregador não encontrado.", 404)
    if request.method in ("POST", "PUT"):
        try:
            foto_base64, foto_tipo = _ler_foto_enviada()
        except ValueError as exc:
            return erro(str(exc))
        if not foto_base64:
            return erro("Envie a foto (arquivo jpg, png ou webp).")
        atualizado = store.atualizar_entregador(
            entregador_id, {"foto_base64": foto_base64, "foto_tipo": foto_tipo})
        return jsonify({"ok": True,
                        "entregador": _visao_entregador_cadastro(atualizado)})
    if not e.get("foto_base64"):
        return erro("Este entregador ainda não tem foto.", 404)
    return Response(base64.b64decode(e["foto_base64"]),
                    mimetype=e.get("foto_tipo") or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})



# --------------------------------------------------------------------------
# Lista de compra pro fornecedor + relatório de vendas (padrão Bar do Zé)
# --------------------------------------------------------------------------
def _nome_loja():
    return (_config_mp().get("nome_loja") or "").strip() or "Hamburgueria"


def meta_estoque(produto):
    """Meta = até onde abastecer. 0/automática = mínimo + 1 caixa."""
    p = _campos_estoque(produto)
    minimo = int(p.get("estoque_minimo") or 0)
    if p["estoque_meta"] > minimo:
        return p["estoque_meta"]
    return minimo + p["unidades_por_caixa"]


def _chave_fornecedor(nome):
    texto = unicodedata.normalize("NFKD", str(nome or "").strip().lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", texto)


def item_lista_compra(produto, pedidos):
    p = _campos_estoque(produto)
    if not parse_bool(p.get("controla_estoque"), True):
        return None
    disponivel = estoque_disponivel(p, pedidos)
    minimo = int(p.get("estoque_minimo") or 0)
    if disponivel is None or disponivel > minimo:
        return None
    meta = meta_estoque(p)
    falta = max(1, meta - disponivel)
    caixas = math.ceil(falta / p["unidades_por_caixa"])
    return {
        "produto_id": p["id"], "nome": p["nome"],
        "categoria": p.get("categoria") or "Geral",
        "embalagem": p["embalagem"],
        "estoque": int(p.get("quantidade") or 0),
        "estoque_disponivel": disponivel,
        "estoque_minimo": minimo, "estoque_meta": meta,
        "meta_automatica": not (p["estoque_meta"] > minimo),
        "falta_unidades": falta,
        "unidades_por_caixa": p["unidades_por_caixa"],
        "caixas_sugeridas": caixas,
        "unidades_sugeridas": caixas * p["unidades_por_caixa"],
        "situacao": "zerado" if disponivel <= 0 else "baixo",
        "fornecedor": p["fornecedor"],
        "fornecedor_whatsapp": p["fornecedor_whatsapp"],
    }


def _link_whatsapp(numero, texto):
    digitos = re.sub(r"\D", "", str(numero or ""))
    if len(digitos) in (10, 11):
        digitos = "55" + digitos
    if len(digitos) not in (12, 13):
        return ""
    return "https://wa.me/" + digitos + "?text=" + urllib.parse.quote(texto)


def texto_lista_compra(nome_loja, grupo):
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y")
    linhas = [f"🛒 Lista de compra — {nome_loja} ({hoje})",
              f"Fornecedor: {grupo['fornecedor']}", ""]
    for item in grupo["itens"]:
        linhas.append(
            f"• {item['caixas_sugeridas']} caixa(s) de {item['nome']} "
            f"({item['unidades_por_caixa']} un. por caixa = "
            f"{item['unidades_sugeridas']} un.)")
    linhas += ["", "Pode separar pra mim, por favor? Obrigado!"]
    return "\n".join(linhas)


def gerar_lista_compra(fornecedor_filtro=None):
    pedidos = store.listar_pedidos()
    grupos = {}
    for produto in store.listar_produtos():
        item = item_lista_compra(produto, pedidos)
        if not item:
            continue
        nome_forn = item["fornecedor"] or "Sem fornecedor"
        chave = _chave_fornecedor(nome_forn)
        if fornecedor_filtro and chave != _chave_fornecedor(fornecedor_filtro):
            continue
        grupo = grupos.setdefault(chave, {
            "fornecedor": nome_forn, "chave": chave, "whatsapp": "", "itens": []})
        if not grupo["whatsapp"] and item["fornecedor_whatsapp"]:
            grupo["whatsapp"] = item["fornecedor_whatsapp"]
        grupo["itens"].append(item)
    lista_grupos = sorted(grupos.values(),
                          key=lambda g: (g["fornecedor"] == "Sem fornecedor",
                                         g["fornecedor"].lower()))
    for grupo in lista_grupos:
        grupo["itens"].sort(key=lambda i: (i["categoria"], i["nome"].lower()))
        grupo["total_caixas"] = sum(i["caixas_sugeridas"] for i in grupo["itens"])
        grupo["total_unidades"] = sum(i["unidades_sugeridas"] for i in grupo["itens"])
        grupo["texto"] = texto_lista_compra(_nome_loja(), grupo)
        grupo["whatsapp_link"] = _link_whatsapp(grupo["whatsapp"], grupo["texto"])
    return {
        "nome_loja": _nome_loja(),
        "data": datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y"),
        "grupos": lista_grupos,
        "total_itens": sum(len(g["itens"]) for g in lista_grupos),
        "total_caixas": sum(g["total_caixas"] for g in lista_grupos),
        "fornecedores": sorted({(_campos_estoque(p)["fornecedor"] or "Sem fornecedor")
                                for p in store.listar_produtos()
                                if parse_bool(p.get("controla_estoque"), True)}),
    }


@app.route("/api/lista-compra")
@app.route("/api/dono/lista-compra")
def api_lista_compra():
    return jsonify({"ok": True, **gerar_lista_compra(request.args.get("fornecedor"))})


@app.route("/caixa/lista-compra")
@app.route("/dono/lista-compra")
def tela_lista_compra():
    return render_template(
        "lista_compra.html",
        lista=gerar_lista_compra(request.args.get("fornecedor")))


@app.route("/caixa/lista-compra.txt")
@app.route("/dono/lista-compra.txt")
def lista_compra_texto():
    lista = gerar_lista_compra(request.args.get("fornecedor"))
    texto = ("\n\n".join(g["texto"] for g in lista["grupos"]) if lista["grupos"]
             else f"Lista de compra — {lista['nome_loja']} ({lista['data']})\n\n"
                  "Nada pra comprar agora. Estoque acima do mínimo. 🍔")
    return Response(texto + "\n", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             'attachment; filename="lista-de-compra.txt"'})


@app.route("/caixa/lista-compra.pdf")
@app.route("/dono/lista-compra.pdf")
def lista_compra_pdf():
    lista = gerar_lista_compra(request.args.get("fornecedor"))
    linhas = [f"Lista de compra - {lista['nome_loja']} ({lista['data']})", ""]
    if not lista["grupos"]:
        linhas.append("Nada pra comprar agora. Estoque acima do minimo.")
    for grupo in lista["grupos"]:
        linhas.append(f"Fornecedor: {grupo['fornecedor']}"
                      + (f" - WhatsApp {grupo['whatsapp']}" if grupo["whatsapp"] else ""))
        for item in grupo["itens"]:
            linhas.append(
                f"- {item['caixas_sugeridas']} caixa(s) de {item['nome']} "
                f"({item['unidades_por_caixa']} un. por caixa = "
                f"{item['unidades_sugeridas']} un.) - tem "
                f"{item['estoque_disponivel']}, meta {item['estoque_meta']}")
        linhas.append(f"  Total: {grupo['total_caixas']} caixa(s), "
                      f"{grupo['total_unidades']} unidades")
        linhas.append("")
    return Response(gerar_pdf_texto(linhas), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             'attachment; filename="lista-de-compra.pdf"'})


@app.route("/api/lista-compra/entrada", methods=["POST"])
@app.route("/api/dono/lista-compra/entrada", methods=["POST"])
def api_lista_compra_entrada():
    """Chegou a compra: entrada em caixas de vários itens, uma vez só
    (chave de idempotência impede duplicar se apertar duas vezes)."""
    dados = request.get_json(silent=True) or {}
    chave = str(dados.get("chave_idempotencia") or "").strip()
    if len(chave) < 8:
        return erro("Faltou a chave da entrada. Gere a lista de novo.")
    itens = dados.get("itens") or []
    if not itens:
        return erro("Nenhum item na lista pra dar entrada.")
    planejados = []
    for item in itens:
        produto = store.obter_produto(str(item.get("produto_id") or ""))
        if not produto:
            return erro("Um produto da lista não existe mais. Gere a lista de novo.", 404)
        produto = _campos_estoque(produto)
        try:
            caixas = int(item.get("caixas"))
        except (TypeError, ValueError):
            return erro(f"Caixas inválidas para {produto['nome']}.")
        if caixas < 0 or caixas > 999:
            return erro(f"Caixas inválidas para {produto['nome']}.")
        if caixas:
            planejados.append((produto, caixas))
    if not planejados:
        return erro("Informe pelo menos 1 caixa em algum item.")
    registro = {"criado_em": datetime.now(timezone.utc).isoformat(),
                "itens": [{"produto_id": p["id"], "nome": p["nome"], "caixas": c,
                           "unidades": c * p["unidades_por_caixa"]}
                          for p, c in planejados]}
    if not store.registrar_compra_estoque(chave, registro):
        return jsonify({"ok": True, "ja_processado": True,
                        "mensagem": "Essa entrada já tinha sido feita. Não somei de novo.",
                        "lista": gerar_lista_compra()})
    atualizados = []
    for produto, caixas in planejados:
        nova = int(produto.get("quantidade") or 0) + caixas * produto["unidades_por_caixa"]
        store.atualizar_produto(produto["id"],
                                {"quantidade": nova, "controla_estoque": True})
        atualizados.append({"produto_id": produto["id"], "nome": produto["nome"],
                            "caixas": caixas,
                            "unidades": caixas * produto["unidades_por_caixa"],
                            "estoque_agora": nova})
    total_unidades = sum(a["unidades"] for a in atualizados)
    return jsonify({"ok": True, "ja_processado": False,
                    "atualizados": atualizados,
                    "mensagem": f"✅ Entrada feita: {len(atualizados)} produto(s), "
                                f"{total_unidades} unidades somadas no estoque.",
                    "lista": gerar_lista_compra()})


# Relatório de vendas pra imprimir (A4 no navegador ou PDF do servidor)
def _data_local(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")) \
            .astimezone(ZoneInfo("America/Sao_Paulo")).date()
    except Exception:
        return None


def _periodo_vendas(args):
    hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    def _parse(valor, padrao):
        try:
            return date.fromisoformat(str(valor))
        except (TypeError, ValueError):
            return padrao
    inicio = _parse(args.get("inicio"), hoje)
    fim = _parse(args.get("fim"), inicio)
    if fim < inicio:
        inicio, fim = fim, inicio
    return inicio, fim


def _grupo_pagamento(pedido):
    pag = pedido.get("pagamento") or {}
    forma = pag.get("forma")
    if forma == "pix":
        return "pix"
    if forma == "dinheiro":
        return "dinheiro"
    if forma == "cartao":
        return "cartao"
    if forma == "mercadopago":
        tipo = pag.get("mp_tipo") or (pedido.get("pagamento_mp") or {}).get("tipo_metodo")
        if tipo in ("pix", "bank_transfer"):
            return "pix"
        if tipo in ("credito", "debito", "credit_card", "debit_card"):
            return "cartao"
        return "outros"
    return "outros"


def _pedido_pago(pedido):
    if pedido.get("pagamento_status") == "aprovado":
        return True
    # Legado (antes da padronização): finalizado/entregue era venda feita.
    return (pedido.get("pagamento_status") is None
            and pedido.get("status") in ("finalizado", "entregue"))


def relatorio_vendas(inicio, fim):
    pagas, canceladas = [], []
    for p in store.listar_pedidos():
        pag = p.get("pagamento") or {}
        if p.get("status") != "cancelado" and _pedido_pago(p):
            data_pago = _data_local(pag.get("confirmado_em") or p.get("criado_em"))
            if data_pago and inicio <= data_pago <= fim:
                pagas.append(p)
        elif p.get("status") == "cancelado":
            data_canc = _data_local(p.get("atualizado_em") or p.get("criado_em"))
            if data_canc and inicio <= data_canc <= fim:
                canceladas.append(p)
    pagas.sort(key=lambda p: (p.get("pagamento") or {}).get("confirmado_em")
               or p.get("criado_em") or "")
    canceladas.sort(key=lambda p: p.get("criado_em") or "")
    def soma(grupo=None):
        return round(sum(float(p.get("total") or 0) for p in pagas
                         if grupo is None or _grupo_pagamento(p) == grupo), 2)
    return {
        "inicio": inicio.isoformat(), "fim": fim.isoformat(),
        "nome_loja": _nome_loja(),
        "vendas": pagas, "canceladas": canceladas,
        "totais": {
            "pix": soma("pix"), "cartao": soma("cartao"),
            "dinheiro": soma("dinheiro"), "outros": soma("outros"),
            "geral": soma(),
            "taxas_cartao": round(sum(
                float((p.get("pagamento") or {}).get("taxa_valor") or 0)
                for p in pagas), 2),
            "quantidade": len(pagas),
            "canceladas": len(canceladas),
            "valor_cancelado": round(sum(float(p.get("total") or 0)
                                         for p in canceladas), 2),
        },
    }


def _linha_venda(p):
    pag = p.get("pagamento") or {}
    rotulos = {"pix": "Pix" + (" direto" if pag.get("pix_direto") else ""),
               "cartao": "Cartão", "dinheiro": "Dinheiro",
               "mercadopago": "Mercado Pago"}
    forma = rotulos.get(pag.get("forma"), pag.get("forma") or "")
    if pag.get("forma") == "mercadopago" and pag.get("mp_tipo"):
        forma += " " + {"pix": "Pix", "credito": "crédito",
                        "debito": "débito", "boleto": "boleto"}.get(
                            pag["mp_tipo"], pag["mp_tipo"])
        if pag.get("parcelas") and pag["mp_tipo"] == "credito":
            forma += f" {pag['parcelas']}x"
    quando = pag.get("confirmado_em") or p.get("criado_em") or ""
    try:
        quando_txt = datetime.fromisoformat(
            str(quando).replace("Z", "+00:00")).astimezone(
            ZoneInfo("America/Sao_Paulo")).strftime("%d/%m %H:%M")
    except Exception:
        quando_txt = ""
    itens = ", ".join(f"{i.get('quantidade')}x {i.get('nome')}"
                      for i in p.get("itens") or [])
    return {"numero": p.get("numero"), "quando": quando_txt,
            "cliente": p.get("cliente") or "", "tipo": p.get("tipo") or "",
            "itens": itens, "forma": forma,
            "grupo": _grupo_pagamento(p),
            "recebido": round(float(p.get("total") or 0), 2),
            "taxa": round(float(pag.get("taxa_valor") or 0), 2),
            "cliente_pagou": round(float(pag.get("total_cliente")
                                         or p.get("total") or 0), 2),
            "status": p.get("status")}


@app.route("/api/vendas")
@app.route("/api/dono/vendas")
def api_vendas():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    return jsonify({"ok": True, "inicio": rel["inicio"], "fim": rel["fim"],
                    "nome_loja": rel["nome_loja"],
                    "vendas": [_linha_venda(p) for p in rel["vendas"]],
                    "canceladas": [_linha_venda(p) for p in rel["canceladas"]],
                    "totais": rel["totais"]})


@app.route("/caixa/vendas")
@app.route("/dono/vendas")
def tela_vendas():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    return render_template(
        "vendas.html", rel=rel,
        vendas=[_linha_venda(p) for p in rel["vendas"]],
        canceladas=[_linha_venda(p) for p in rel["canceladas"]])


def _pdf_texto(texto):
    return (str(texto).encode("latin-1", "replace")
            .decode("latin-1").replace("\\", "\\\\")
            .replace("(", "\\(").replace(")", "\\)"))


def gerar_pdf_texto(linhas):
    """PDF simples A4, sem pacote extra: linhas de texto paginadas."""
    quebradas = []
    for linha in linhas:
        while len(linha) > 105:
            corte = linha.rfind(" ", 0, 105)
            corte = corte if corte > 40 else 105
            quebradas.append(linha[:corte])
            linha = "   " + linha[corte:].strip()
        quebradas.append(linha)
    paginas = [quebradas[i:i + 48] for i in range(0, len(quebradas), 48)] or [[]]
    objetos = []
    def obj(corpo):
        objetos.append(corpo if isinstance(corpo, bytes)
                       else corpo.encode("latin-1", "replace"))
        return len(objetos)
    fonte = obj("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    conteudos = []
    for pagina in paginas:
        comandos = ["BT /F1 13 Tf 40 800 Td 15 TL"]
        for i, linha in enumerate(pagina):
            if i:
                comandos.append("T*")
            comandos.append(f"({_pdf_texto(linha)}) Tj")
        comandos.append("ET")
        fluxo = "\n".join(comandos).encode("latin-1", "replace")
        conteudos.append(obj(b"<< /Length " + str(len(fluxo)).encode()
                             + b" >>\nstream\n" + fluxo + b"\nendstream"))
    id_paginas = 2 + len(paginas) * 2 + 1
    ids = []
    for conteudo in conteudos:
        ids.append(obj(f"<< /Type /Page /Parent {id_paginas} 0 R "
                       f"/MediaBox [0 0 595 842] /Contents {conteudo} 0 R "
                       f"/Resources << /Font << /F1 {fonte} 0 R >> >> >>"))
    obj(f"<< /Type /Pages /Kids [{' '.join(f'{i} 0 R' for i in ids)}] "
        f"/Count {len(ids)} >>")
    catalogo = obj(f"<< /Type /Catalog /Pages {id_paginas} 0 R >>")
    saida = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, corpo in enumerate(objetos, 1):
        offsets.append(len(saida))
        saida += f"{i} 0 obj\n".encode() + corpo + b"\nendobj\n"
    xref = len(saida)
    saida += f"xref\n0 {len(objetos) + 1}\n".encode()
    saida += b"0000000000 65535 f \n"
    for off in offsets:
        saida += f"{off:010d} 00000 n \n".encode()
    saida += (f"trailer\n<< /Size {len(objetos) + 1} /Root {catalogo} 0 R >>"
              f"\nstartxref\n{xref}\n%%EOF").encode()
    return bytes(saida)


def gerar_pdf_vendas(rel):
    def brl(v):
        return "R$ " + f"{float(v):.2f}".replace(".", ",")
    linhas = [f"Vendas - {rel['nome_loja']}",
              f"Periodo: {rel['inicio']} a {rel['fim']}", ""]
    for p in rel["vendas"]:
        l = _linha_venda(p)
        linhas.append(f"#{l['numero']} {l['quando']} {l['cliente']} - {l['forma']}"
                      f" - recebido {brl(l['recebido'])}"
                      + (f" (taxa {brl(l['taxa'])}, cliente pagou "
                         f"{brl(l['cliente_pagou'])})" if l["taxa"] else "")
                      + f" - {l['status']}")
        linhas.append(f"   {l['itens']}")
    t = rel["totais"]
    linhas += ["", f"Total Pix: {brl(t['pix'])}",
               f"Total cartao (recebido): {brl(t['cartao'])}",
               f"Total dinheiro: {brl(t['dinheiro'])}"]
    if t["outros"]:
        linhas.append(f"Total outros (boleto etc.): {brl(t['outros'])}")
    linhas += [f"Taxas do cartao pagas pelos clientes: {brl(t['taxas_cartao'])}",
               f"TOTAL RECEBIDO: {brl(t['geral'])} em {t['quantidade']} venda(s)",
               "", f"Canceladas (fora do total): {t['canceladas']} "
                   f"({brl(t['valor_cancelado'])})"]
    for p in rel["canceladas"]:
        l = _linha_venda(p)
        linhas.append(f"#{l['numero']} {l['quando']} {l['cliente']} - "
                      f"{l['forma']} - {brl(l['recebido'])} - cancelado")
    return gerar_pdf_texto(linhas)


@app.route("/caixa/vendas.pdf")
@app.route("/dono/vendas.pdf")
def vendas_pdf():
    inicio, fim = _periodo_vendas(request.args)
    rel = relatorio_vendas(inicio, fim)
    nome = f"vendas-{rel['inicio']}-a-{rel['fim']}.pdf"
    return Response(gerar_pdf_vendas(rel), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{nome}"'})


# --------------------------------------------------------------------------
# API — fila de impressão das notinhas (caixa)
# Todo pedido nasce "pendente". O caixa imprime (automático ou pela fila)
# e marca como impresso; a fila fica no servidor, então recarregar o
# caixa ou fechar/abrir não perde nenhuma notinha.
# --------------------------------------------------------------------------
def _impressao(pedido):
    imp = pedido.get("impressao") or {}
    return {"status": imp.get("status") or "pendente",
            "impresso_em": imp.get("impresso_em"),
            "vezes": int(imp.get("vezes") or 0)}


def _fila_impressao():
    pendentes = [p for p in store.listar_pedidos()
                 if _impressao(p)["status"] == "pendente"
                 and p.get("status") != "cancelado"]
    return sorted(pendentes, key=lambda p: p.get("numero") or 0)


@app.route("/api/impressao/fila", methods=["GET"])
def api_fila_impressao():
    fila = _fila_impressao()
    return jsonify({"ok": True, "pendentes": len(fila), "pedidos": fila})


@app.route("/api/pedidos/<pedido_id>/impressao/marcar-impresso",
           methods=["POST"])
def api_marcar_impresso(pedido_id):
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    imp = _impressao(pedido)
    imp["status"] = "impresso"
    imp["impresso_em"] = datetime.now(timezone.utc).isoformat()
    imp["vezes"] += 1
    atualizado = store.atualizar_pedido(pedido_id, {"impressao": imp})
    return jsonify({"ok": True, "pedido": atualizado})


@app.route("/api/pedidos/<pedido_id>/impressao/marcar-pendente",
           methods=["POST"])
def api_marcar_pendente(pedido_id):
    """Devolve a notinha para a fila (ex.: impressora sem papel)."""
    pedido = store.obter_pedido(pedido_id)
    if not pedido:
        return erro("Pedido não encontrado.", 404)
    imp = _impressao(pedido)
    imp["status"] = "pendente"
    atualizado = store.atualizar_pedido(pedido_id, {"impressao": imp})
    return jsonify({"ok": True, "pedido": atualizado})


def _notinha_texto(p):
    linhas = ["=" * 40, "CARDAPIO DIGITAL", f"PEDIDO #{p.get('numero')}",
              (p.get("criado_em") or "")[:16].replace("T", " "),
              f"Tipo: {p.get('tipo') or ''}"]
    if p.get("cliente"):
        linhas.append(f"Cliente: {p['cliente']}")
    if p.get("telefone"):
        linhas.append(f"Telefone: {p['telefone']}")
    if p.get("mesa"):
        linhas.append(f"Mesa: {p['mesa']}")
    end = p.get("endereco") or {}
    if end:
        linhas.append("Endereco: " + ", ".join(str(x) for x in [
            end.get("rua") or end.get("logradouro"), end.get("numero"),
            end.get("complemento"), end.get("bairro"), end.get("cidade"),
            end.get("uf"), ("CEP " + str(end["cep"])) if end.get("cep") else "",
        ] if x))
    linhas.append("-" * 40)
    for item in p.get("itens", []):
        linhas.append(f"{item.get('quantidade')}x {item.get('nome')}  "
                      f"R$ {float(item.get('subtotal') or 0):.2f}".replace(".", ","))
        for ad in item.get("adicionais") or []:
            linhas.append(f"   + {ad.get('nome')}")
        if item.get("observacao"):
            linhas.append(f"   Obs.: {item['observacao']}")
    linhas.append("-" * 40)
    if float(p.get("taxa_entrega") or 0) > 0:
        linhas.append(f"Subtotal: R$ {float(p.get('subtotal') or 0):.2f}".replace(".", ","))
        linhas.append(f"Taxa de entrega: R$ {float(p.get('taxa_entrega') or 0):.2f}".replace(".", ","))
    linhas.append(f"TOTAL: R$ {float(p.get('total') or 0):.2f}".replace(".", ","))
    pag = p.get("pagamento") or {}
    if float(pag.get("taxa_valor") or 0) > 0:
        linhas.append(f"Taxa cartao: R$ {float(pag['taxa_valor']):.2f}".replace(".", ","))
        linhas.append(f"Cliente pagou: R$ {float(pag.get('total_cliente') or 0):.2f}".replace(".", ","))
    linhas.append(f"Pagamento: {pag.get('forma') or ''}"
                  + (" (Pix direto)" if pag.get("pix_direto") else ""))
    linhas.append("PAGO" if p.get("pagamento_status") == "aprovado"
                  else "AGUARDANDO PAGAMENTO")
    if p.get("codigo_pix_confirmacao"):
        linhas.append(f"Codigo Pix anti-calote: {p['codigo_pix_confirmacao']}")
    if pag.get("forma") == "mercadopago":
        mp = p.get("pagamento_mp") or {}
        linhas.append(f"Mercado Pago: {p.get('pagamento_status') or 'aguardando'}"
                      + (f" ({mp.get('metodo')}" if mp.get("metodo") else "")
                      + (f", {mp.get('parcelas')}x" if mp.get("parcelas") else "")
                      + (")" if mp.get("metodo") else ""))
    if pag.get("troco_para"):
        linhas.append(f"Troco para: R$ {float(pag['troco_para']):.2f}".replace(".", ","))
    if p.get("codigo_confirmacao"):
        linhas.append(f"Codigo de confirmacao: {p['codigo_confirmacao']}")
    nome_ent = (p.get("entregador") or {}).get("nome")
    if nome_ent:
        linhas.append(f"Entregador: {nome_ent}")
    linhas.append("=" * 40)
    return "\n".join(linhas)


@app.route("/api/impressao/fila/arquivo", methods=["GET"])
def api_arquivo_fila():
    """Baixa todas as notinhas pendentes num .txt para imprimir depois.

    Baixar NÃO marca como impresso: a fila continua até imprimir de verdade.
    """
    fila = _fila_impressao()
    texto = "\n\n\n".join(_notinha_texto(p) for p in fila) or \
        "Nenhuma notinha pendente na fila.\n"
    return Response(texto + "\n", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             "attachment; filename=notinhas-pendentes.txt"})




# --------------------------------------------------------------------------
# Integração iFood (discreta: aba iFood no painel do dono, /dono/ifood).
# Credenciais só por ambiente; sem elas o resto funciona normalmente.
# --------------------------------------------------------------------------
try:
    from ifood_integracao import registrar_ifood as _registrar_ifood
    _registrar_ifood(app, store, sessao_dono_valida,
                     push_fn=_disparar_notificacao_dono, tema={'fundo':'#0d0d0d','card':'#1e1e1e','borda':'#3a3527','texto':'#f5f1e6'},
                     voltar_url="/caixa", nome_loja="Hamburgueria")
except Exception as _erro_ifood:  # integração nunca derruba o cardápio
    print("Integração iFood não carregou:", _erro_ifood)



# ---------- venda/ativacao: 7 dias gratis + compra + anti-abuso ----------
def _lic_col(nome):
    try:
        store.garantir_conexao()
        return store.db[nome] if store.db is not None else None
    except Exception:
        return None
def _lic_ip():
    return (request.headers.get("X-Forwarded-For","").split(",")[0].strip()
            or request.remote_addr or "")
def _lic_hash(v):
    return hashlib.sha256(str(v or "").strip().lower().encode()).hexdigest()
def _licenca_atual():
    col=_lic_col("licenca")
    return col.find_one({"_id":"licenca"}) if col is not None else None
def _licenca_expirada():
    lic=_licenca_atual()
    return bool(lic and not lic.get("paga") and lic.get("valida_ate") is not None
                and time.time()>float(lic["valida_ate"]))

@app.before_request
def _licenca_bloqueio_caixa():
    if request.path in ("/caixa","/dono","/admin","/estoque") and _licenca_expirada():
        return Response("""<!DOCTYPE html><html lang=pt-BR><head><meta charset=UTF-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Teste encerrado</title></head>
<body style="font-family:system-ui;padding:24px;text-align:center">
<h1>Seu teste grátis de 7 dias acabou</h1>
<p>Para continuar usando o caixa, compre a ativação:</p>
<p><a href="/ativacao" style="font-size:20px;font-weight:800">Comprar ativação →</a></p>
</body></html>""", mimetype="text/html")

@app.route("/api/ativacao/gratis", methods=["POST"])
def api_ativacao_gratis_cardapio():
    dados=request.get_json(force=True,silent=True) or {}
    registro=str(dados.get("registro") or dados.get("whatsapp") or "").strip()
    aparelho=str(dados.get("device_id") or "").strip()
    if not registro:
        return jsonify({"ok":False,"erro":"Informe seu WhatsApp."}),400
    col=_lic_col("testes_gratis"); lic=_lic_col("licenca")
    if col is None or lic is None:
        return jsonify({"ok":False,"erro":"Banco indisponível agora."}),503
    ip=_lic_ip()
    ja=col.find_one({"$or":[{"ip":ip},{"registro_hash":_lic_hash(registro)}]
                     +([{"aparelho":aparelho}] if aparelho else [])})
    if ja:
        return jsonify({"ok":False,"free_acabou":True,
            "erro":"Seu uso grátis acabou. Para continuar, compre a ativação.",
            "comprar":"/ativacao"}),403
    chave="FREE-"+secrets.token_hex(8).upper(); valida_ate=time.time()+7*24*3600
    col.insert_one({"ip":ip,"aparelho":aparelho,"registro_hash":_lic_hash(registro),
                    "chave":chave,"criado_em":time.time(),"valida_ate":valida_ate})
    lic.update_one({"_id":"licenca"},{"$set":{"chave":chave,"tipo":"gratis7d",
        "paga":False,"valida_ate":valida_ate}},upsert=True)
    pac=_lic_col("pacotes")
    if pac is not None:
        pac.update_many({"ativacao_temporaria":True,"valida_ate":{"$lt":time.time()}},
            {"$set":{"status_pacote":"vencido_gratis","ativacao_temporaria":False}})
        pac.insert_one({"chave_ativacao":chave,"ativacao_temporaria":True,
            "tipo_ativacao":"gratis7d","status_pacote":"temporario_gratis",
            "registro":registro,"ip":ip,"aparelho":aparelho,
            "registro_hash":_lic_hash(registro),"criado_em":time.time(),
            "valida_ate":valida_ate})
    return jsonify({"ok":True,"chave":chave,"valida_ate":valida_ate,"dias":7})

@app.route("/api/ativacao/comprar", methods=["POST"])
def api_ativacao_comprar_cardapio():
    token=os.environ.get("ACCESS_TOKEN_LOJA","").strip()
    dados0=request.get_json(force=True,silent=True) or {}
    forma=dados0.get("forma") or "pix"
    preco=float(os.environ.get("PRECO_ATIVACAO_CARTAO" if forma=="cartao" else "PRECO_ATIVACAO","350" if forma=="cartao" else "250") or (350 if forma=="cartao" else 250))
    if not token:
        return jsonify({"ok":False,"erro":"Pagamento ainda não configurado (ACCESS_TOKEN_LOJA)."}),503
    dados=request.get_json(force=True,silent=True) or {}
    chave="ATIV-"+secrets.token_hex(8).upper()
    base=request.host_url.rstrip("/")
    pref={"items":[{"title":"Ativação cardápio digital","quantity":1,
                     "unit_price":preco,"currency_id":"BRL"}],
          "external_reference":chave,
          "back_urls":{"success":base+"/ativacao/sucesso?chave="+chave,
                       "failure":base+"/ativacao","pending":base+"/ativacao"},
          "auto_return":"approved"}
    req=urllib.request.Request("https://api.mercadopago.com/checkout/preferences",
        data=json.dumps(pref).encode(),method="POST",
        headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req,timeout=20) as r:
            resp=json.loads(r.read())
    except Exception as e:
        return jsonify({"ok":False,"erro":"Mercado Pago recusou: "+str(e)[:200]}),502
    col=_lic_col("ativacoes")
    if col is not None:
        col.insert_one({"chave":chave,"status":"pendente","preco":preco,
                        "criado_em":time.time()})
    return jsonify({"ok":True,"chave":chave,"link":resp.get("init_point")})

@app.route("/ativacao/sucesso")
def ativacao_sucesso_cardapio():
    chave=str(request.args.get("chave") or "").strip().upper()
    col=_lic_col("ativacoes"); lic=_lic_col("licenca")
    # confirma no Mercado Pago pelo external_reference antes de liberar
    token=os.environ.get("ACCESS_TOKEN_LOJA","").strip(); aprovado=False
    if token and chave:
        try:
            req=urllib.request.Request(
              "https://api.mercadopago.com/v1/payments/search?external_reference="+chave,
              headers={"Authorization":"Bearer "+token})
            with urllib.request.urlopen(req,timeout=20) as r:
                for pg in json.loads(r.read()).get("results",[]):
                    if pg.get("status")=="approved": aprovado=True
        except Exception:
            pass
    if aprovado and lic is not None:
        lic.update_one({"_id":"licenca"},{"$set":{"chave":chave,"tipo":"paga",
            "paga":True,"valida_ate":None}},upsert=True)
        if col is not None: col.update_one({"chave":chave},{"$set":{"status":"approved"}})
        return Response("<h1>✅ Ativação confirmada!</h1><p>Uso liberado sem prazo. <a href='/caixa'>Abrir o caixa</a></p>",mimetype="text/html")
    return Response("<h1>Pagamento ainda não confirmado</h1><p>Se já pagou, recarregue em instantes. <a href='/ativacao'>Voltar</a></p>",mimetype="text/html")

@app.route("/ativacao")
def ativacao_cardapio():
    return Response("""<!DOCTYPE html><html lang=pt-BR><head><meta charset=UTF-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Comprar ativação — Cardápio Digital</title>
<style>*{box-sizing:border-box}body{margin:0;background:#050208;color:#fff;font-family:system-ui;background-image:radial-gradient(600px 300px at 85% -5%,#7c1d9e55,transparent),radial-gradient(500px 260px at 0% 30%,#1d3a9e44,transparent)}
.wrap{max-width:760px;margin:0 auto;padding:34px 18px 44px}.topo h1{font-size:38px;line-height:1.05;margin:0;text-transform:uppercase}.rosa{color:#ff2ea6}.laranja{color:#ff7a1a}
.topo p{color:#cfc7e8;line-height:1.55}.planos{display:flex;gap:18px;margin-top:22px;overflow-x:auto;scroll-snap-type:x mandatory;padding:20px 4px 22px}
.plano{flex:0 0 86%;scroll-snap-align:center;background:#101014;border-radius:18px;padding:22px;border:1.5px solid}
.pix{border-color:#00e5a0;box-shadow:0 0 22px #00e5a055}.cartao{border-color:#ff7a1a;box-shadow:0 0 22px #ff7a1a55}
.plano h2{margin:0;letter-spacing:2px}.preco{font-size:44px;font-weight:900;margin:12px 0}.pix .preco{color:#00e5a0}.cartao .preco{color:#ff7a1a}
ul{line-height:1.9;color:#e6e1f5;padding-left:20px}button{width:100%;padding:17px;border:0;border-radius:14px;font-size:17px;font-weight:900;cursor:pointer}
.pix button{background:#00e5a0;color:#04150a}.cartao button{background:#ff7a1a;color:#1a0d00}
.gratis{width:100%;background:#22c55e;color:#04150a;margin:18px 0;box-shadow:0 0 18px #22c55e66}
input{width:100%;background:#0a0616;border:1px solid #3a2a5e;color:#fff;border-radius:12px;padding:15px;font-size:16px}
#msg{color:#ffb3b3;line-height:1.5}</style></head><body><div class=wrap>
<div class=topo><h1>Cardápio <span class=rosa>Digital</span><br><span class=laranja>completo</span></h1>
<p>Teste <b>7 dias grátis</b> ou compre a ativação sem prazo, chave na hora.</p></div>
<input id=reg placeholder="Seu WhatsApp">
<button class=gratis id=bf>🎁 Uso grátis 7 dias</button>
<div class=planos>
<div class="plano pix"><h2>⚡ PIX</h2><div class=preco>R$ 250,00</div><ul><li>✔ Ativação sem prazo</li><li>✔ Chave na hora</li><li>✔ Pagamento único</li></ul><button id=bp>COMPRAR AGORA</button></div>
<div class="plano cartao"><h2>💳 CARTÃO</h2><div class=preco>R$ 350,00</div><ul><li>✔ Em até 12x</li><li>✔ Ativação sem prazo</li><li>✔ Chave na hora</li></ul><button id=bc>COMPRAR AGORA</button></div>
</div><p id=msg></p><div id="portfolio" style="display:flex;gap:14px;align-items:center;background:linear-gradient(90deg,#150a24,#0a0616);border:1.5px solid #7c1d9e;border-radius:22px;padding:16px;margin-top:26px;box-shadow:0 0 22px #7c1d9e55">
<img id="ghFoto" src="https://github.com/ferraribilly.png" style="width:72px;height:72px;border-radius:50%;border:3px solid #ff2ea6">
<div style="flex:1;text-align:left">
<div id="ghNome" style="font-weight:900;font-size:18px">William Henrique</div>
<div style="color:#b9a8e8;font-size:14px">@ferraribilly · desenvolvedor do sistema</div>
<div id="ghInfo" style="color:#d8d2ea;font-size:14px;margin-top:4px"></div>
<a href="https://github.com/ferraribilly" target="_blank" style="color:#22c55e;font-weight:800;font-size:14px">Ver portfólio no GitHub →</a>
</div></div>
</div><script>
let dev=localStorage.getItem("aparelho_id");if(!dev){dev=Math.random().toString(36).slice(2)+Date.now();localStorage.setItem("aparelho_id",dev)}
const msg=document.getElementById("msg");
document.getElementById("bf").onclick=async()=>{const r=await(await fetch("/api/ativacao/gratis",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({registro:document.getElementById("reg").value,device_id:dev})})).json();
msg.textContent=r.ok?("Teste ativado por 7 dias! Chave: "+r.chave):(r.erro||"Erro.")};
async function comprar(forma){const r=await(await fetch("/api/ativacao/comprar",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({forma:forma})})).json();
if(r.ok&&r.link)location.href=r.link;else msg.textContent=r.erro||"Erro."}
document.getElementById("bp").onclick=()=>comprar("pix");
document.getElementById("bc").onclick=()=>comprar("cartao");
fetch("https://api.github.com/users/ferraribilly").then(r=>r.json()).then(u=>{
if(u.avatar_url)document.getElementById("ghFoto").src=u.avatar_url;
if(u.name)document.getElementById("ghNome").textContent=u.name;
document.getElementById("ghInfo").textContent=(u.public_repos||0)+" projetos públicos"+(u.location?" · "+u.location:"")+(u.bio?" · "+u.bio:"");
}).catch(()=>{});
</script></body></html>""",mimetype="text/html")

if __name__ == "__main__":
    porta = int(os.environ.get("PORT", "5000"))
    print(f"Cardápio Digital rodando: cardápio em http://127.0.0.1:{porta}/cardapio "
          f"| caixa em http://127.0.0.1:{porta}/caixa "
          f"| entregador em http://127.0.0.1:{porta}/entregador (modo: {store.modo})")
    if store.modo == "demonstracao":
        print("AVISO: MODO DEMONSTRAÇÃO em memória — configure MONGO_URI no .env "
              "para usar o MongoDB de verdade. (O registro do dono/empresa "
              "fica em dados_locais.json e sobrevive a reiniciar; produtos "
              "e pedidos, não.)")
    app.run(host="0.0.0.0", port=porta, debug=False)
