"""Painel: mostra o consumo da SerpApi e lê/grava o config.json no GitHub. Usa só a biblioteca padrão."""
import base64
import hmac
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import monitor

PAGINA = Path(__file__).parent / "front" / "index.html"
CAMPOS = {"origem", "destino", "data_ida", "data_ida_ate", "data_volta",
          "data_volta_ate", "adultos", "preco_maximo"}
falhas = []  # horários das senhas erradas


def inteiro(valor, minimo, maximo):
    return type(valor) is int and minimo <= valor <= maximo


def validar(config):
    """Devolve uma cópia limpa da configuração ou levanta ValueError."""
    voos = config.get("voos")
    if not isinstance(voos, list) or not 1 <= len(voos) <= 5:
        raise ValueError("informe de 1 a 5 viagens")
    if not inteiro(config.get("buscas_por_execucao"), 1, 20):
        raise ValueError("combinações por execução deve ficar entre 1 e 20")
    if not inteiro(config.get("execucoes_por_dia"), 1, 48):
        raise ValueError("execuções por dia deve ficar entre 1 e 48")
    hoje = datetime.now(timezone(timedelta(hours=-3))).date()
    limpos = []
    for voo in voos:
        voo = {k: v for k, v in voo.items() if k in CAMPOS}
        for campo in ("origem", "destino"):
            if not re.fullmatch(r"[A-Z]{3}", str(voo.get(campo, ""))):
                raise ValueError(f"{campo} deve ter 3 letras")
        if not inteiro(voo.get("adultos"), 1, 9):
            raise ValueError("adultos deve ficar entre 1 e 9")
        preco = voo.get("preco_maximo")
        if type(preco) not in (int, float) or not 0 < preco < 1_000_000:
            raise ValueError("preço máximo inválido")
        for inicio, fim in (("data_ida", "data_ida_ate"), ("data_volta", "data_volta_ate")):
            if fim in voo and inicio not in voo:
                raise ValueError(f"{fim} sem {inicio}")
            if inicio in voo:
                primeira = date.fromisoformat(voo[inicio])
                ultima = date.fromisoformat(voo.get(fim, voo[inicio]))
                if not 0 <= (ultima - primeira).days <= 30:
                    raise ValueError("intervalo de datas inválido")
        if "data_ida" not in voo or not monitor.combinacoes(voo, hoje):
            raise ValueError("não há datas futuras válidas")
        limpos.append(voo)
    return {"buscas_por_execucao": config["buscas_por_execucao"],
            "execucoes_por_dia": config["execucoes_por_dia"], "voos": limpos}


def github(metodo, url, corpo=None):
    req = urllib.request.Request(url, method=metodo, data=json.dumps(corpo).encode() if corpo else None)
    req.add_header("Authorization", f"Bearer {os.environ['GITHUB_TOKEN']}")
    req.add_header("Accept", "application/vnd.github+json")
    with urllib.request.urlopen(req, timeout=30) as resposta:
        return json.load(resposta)


def arquivo_config():
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPO']}/contents/config.json"
    ramo = os.environ.get("GITHUB_BRANCH", "main")
    return url, ramo, github("GET", url + "?ref=" + urllib.parse.quote(ramo))


def consumo():
    """Consulta a Account API (não gasta buscas). Nunca devolve a chave ao navegador."""
    url = "https://serpapi.com/account.json?" + urllib.parse.urlencode({"api_key": os.environ["SERPAPI_KEY"]})
    with urllib.request.urlopen(url, timeout=30) as resposta:
        conta = json.load(resposta)
    campos = ("this_month_usage", "total_searches_left", "searches_per_month", "plan_renewal_date")
    return {c: conta.get(c) for c in campos}


def salvar(config):
    url, ramo, atual = arquivo_config()
    texto = json.dumps(config, indent=2) + "\n"
    github("PUT", url, {
        "message": "Atualiza config.json pelo painel",
        "content": base64.b64encode(texto.encode()).decode(),
        "sha": atual["sha"],
        "branch": ramo,
    })


class Painel(BaseHTTPRequestHandler):
    def responder(self, status, corpo, tipo="text/plain; charset=utf-8"):
        dados = corpo.encode() if isinstance(corpo, str) else corpo
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)

    def do_GET(self):
        if self.path == "/":
            self.responder(200, PAGINA.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/dados":
            self.dados()
        else:
            self.responder(404, "Não encontrado")

    def autorizado(self):
        agora = time.time()
        falhas[:] = [t for t in falhas if agora - t < 900]
        if len(falhas) >= 10:
            self.responder(429, "Muitas tentativas. Aguarde 15 minutos.")
            return False
        senha = os.environ["SENHA_PAINEL"].encode()
        recebida = urllib.parse.unquote(self.headers.get("X-Senha", "")).encode()
        if not hmac.compare_digest(recebida, senha):
            falhas.append(agora)
            self.responder(401, "Senha incorreta")
            return False
        return True

    def dados(self):
        if not self.autorizado():
            return
        try:
            atual = arquivo_config()[2]
            config = json.loads(base64.b64decode(atual["content"]))
        except Exception as erro:
            print("Erro ao ler do GitHub:", erro, flush=True)
            return self.responder(502, "Não foi possível ler o config.json. Veja os logs.")
        try:
            uso = consumo()
        except Exception as erro:  # sem o consumo, o painel ainda permite editar
            print("Erro na SerpApi:", type(erro).__name__, flush=True)
            uso = None
        self.responder(200, json.dumps({"config": config, "consumo": uso}), "application/json")

    def do_POST(self):
        if self.path != "/salvar":
            return self.responder(404, "Não encontrado")
        if not self.autorizado():
            return
        try:
            tamanho = int(self.headers.get("Content-Length", 0))
            if not 0 < tamanho <= 10_000:
                raise ValueError("tamanho inválido")
            config = validar(json.loads(self.rfile.read(tamanho)))
        except (ValueError, TypeError, AttributeError) as erro:
            return self.responder(400, f"Dados inválidos: {erro}")
        try:
            salvar(config)
        except Exception as erro:
            print("Erro no GitHub:", erro, flush=True)
            return self.responder(502, "Não foi possível salvar no GitHub. Veja os logs.")
        self.responder(200, "Salvo no GitHub!")


if __name__ == "__main__":
    for nome in ("GITHUB_TOKEN", "GITHUB_REPO", "SENHA_PAINEL", "SERPAPI_KEY"):
        if not os.environ.get(nome):
            raise SystemExit(f"Falta a variável de ambiente {nome}")
    if len(os.environ["SENHA_PAINEL"]) < 12:
        raise SystemExit("SENHA_PAINEL precisa ter pelo menos 12 caracteres")
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Painel).serve_forever()
