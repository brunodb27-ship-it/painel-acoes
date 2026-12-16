"""Mercado segurador: lucro, prêmios e crescimento por grupo, empresa, linha e ramo (SUSEP/SES).

Fonte: SES da SUSEP (BaseCompleta.zip, a mesma base que a Siscorp usa nos rankings de lucro).
A SUSEP atualiza o arquivo mais ou menos uma vez por semana; o robô só baixa de novo quando ele muda.

Uso:  python pipeline/seguros.py                 (baixa se a base mudou)
      python pipeline/seguros.py --forcar        (baixa mesmo sem mudança)
      python pipeline/seguros.py --zip base.zip  (usa um zip já baixado)

Grava docs/data/seguros.json (o que a aba usa) e docs/data/seguros_diag.json (conferência das contas).
Só usa a biblioteca padrão do Python.
"""
import argparse, csv, io, json, os, re, sys, tempfile, time, urllib.request, zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "docs" / "data"
SAIDA = DADOS / "seguros.json"
DIAG = DADOS / "seguros_diag.json"
URL_SES = "https://www2.susep.gov.br/redarq.asp?arq=BaseCompleta.zip"
DESDE = "201901"
UA = {"User-Agent": "Mozilla/5.0 (painel-acoes; dados publicos SES/SUSEP)"}
ANOS_HIST = 6   # quantos períodos de 12 meses para trás guardar (crescimento e CAGR)

# medidas de Ses_seguros.csv (em R$)
MEDIDAS = {"emitido": "premio_emitido2", "ganho": "premio_ganho", "sinistro": "sinistro_ocorrido"}
# contas de Ses_Balanco.csv (valores acumulados no ano). 518 = lucro líquido, 3333 = patrimônio líquido.
CONTAS = {"6183": "pe", "4027": "pg", "11232": "sin", "11238": "ress", "518": "l", "3333": "pl",
          # base do "% s/ PG+RGP" da Siscorp: prêmio ganho líquido do resseguro cedido + rendas ganhas de previdência
          "11323": "rc", "11246": "vr", "6256": "vo", "7178": "rp", "6486": "cp"}
PGR = ("pg", "rc", "vr", "vo", "rp", "cp")
# contas extras para descobrir (receita de previdência, prêmio retido etc.): entram só no diagnóstico
SEM_GRUPO = {"01225", "99999", ""}

LINHAS = [
    ("vida", "Vida", {"0993", "1391", "0991", "2293"}, None),
    ("prestamista", "Prestamista", {"0977", "1377", "1061"}, None),
    ("ap", "Acidentes pessoais", {"0982", "1381", "0981"}, None),
    ("pessoas_outros", "Outros de pessoas", set(), {"09", "13"}),
    ("auto", "Automóvel", set(), {"05"}),
    ("patrimonial", "Patrimonial", set(), {"01"}),
    ("responsabilidades", "Responsabilidades", set(), {"03"}),
    ("transportes", "Transportes", set(), {"06"}),
    ("riscos_fin", "Garantia e riscos financeiros", set(), {"07"}),
    ("credito", "Crédito", set(), {"08"}),
    ("habitacional", "Habitacional", set(), {"10"}),
    ("rural", "Rural", set(), {"11"}),
    ("outros", "Outros ramos", set(), None),
]
PREV = ("prev", "Previdência (VGBL e afins)")
DPVAT = re.compile(r"DPVAT|DPEM", re.I)
PREVRE = re.compile(r"VGBL|PGBL|SOBREVIV", re.I)

SIGLAS = {"HDI", "BB", "AXA", "AIG", "BTG", "XP", "MAG", "BNP", "UBF", "MBM", "AGF", "IRB", "BMG", "PAN", "CNP", "EZZE", "QBE",
          "SBCE", "FATOR", "GBOEX", "ACE", "USEBENS", "HDVI"}
MINUSC = {"de", "do", "da", "dos", "das", "e", "em", "para"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def num(s):
    s = (s or "").strip()
    if not s:
        return 0.0
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def ler(zf, nome):
    """CSV do zip (nome sem diferenciar maiúsculas), separador ';', cabeçalho em minúsculas."""
    alvo = {n.lower().split("/")[-1]: n for n in zf.namelist()}
    real = alvo.get(nome.lower())
    if not real:
        return None
    txt = io.TextIOWrapper(zf.open(real), encoding="cp1252", newline="")
    rd = csv.reader(txt, delimiter=";")
    cab = [c.strip().lower() for c in next(rd)]
    return cab, rd


def linha_do_ramo(cod, nome):
    if DPVAT.search(nome or ""):
        return None
    if PREVRE.search(nome or ""):
        return PREV[0]
    for lid, _, cods, _ in LINHAS:
        if cod in cods:
            return lid
    for lid, _, _, grupos in LINHAS:
        if grupos and cod[:2] in grupos:
            return lid
    return "outros"


def nomes_amigaveis():
    out = {}
    arq = RAIZ / "pipeline" / "seguros_nomes.txt"
    if not arq.exists():
        return out
    for ln in arq.read_text(encoding="utf-8").splitlines():
        if not ln.strip() or ln.startswith("#"):
            continue
        p = [x.strip() for x in ln.split("|")]
        if len(p) >= 2:
            out[p[0].lower()] = p[1]
    return out


def limpa_nome(n):
    n = re.sub(r"\s+", " ", (n or "").strip())
    n = re.sub(r"\b(S\.?\s?A\.?|S/A|LTDA\.?)(?=\s|$)", "", n, flags=re.I)
    n = re.sub(r"\b(COMPANHIA|CIA\.?)\s+(DE\s+)?", "", n, flags=re.I)
    n = re.sub(r"\s{2,}", " ", n).strip(" -.,")
    n = re.sub(r"\s+(de|do|da|e)$", "", n, flags=re.I)
    if n.upper() == n:
        p = []
        for i, w in enumerate(n.split(" ")):
            lw = w.lower()
            p.append(w if w in SIGLAS else lw if (lw in MINUSC and i) else w.capitalize())
        n = " ".join(p)
    return n


def nome_ramo_bonito(cod, nm, todos):
    b = re.sub(r"\s*\(RUN OFF\)", "", nm, flags=re.I).strip()
    b = re.sub(r"^\d{3,4}\s*-\s*", "", b)
    if b.upper() == b or b.lower() == b:
        b = b[:1].upper() + b[1:].lower()
        b = re.sub(r"\b(efpc|vgbl|pgbl|dpvat|rc|rcf|dpem)\b", lambda m: m.group(1).upper(), b, flags=re.I)
    if cod[:2] == "13" and "indiv" not in b.lower():
        b += " individual"
    elif cod[:2] == "09" and not re.search(r"grupo|coletiv", b, re.I) and any(
            k[:2] == "13" and todos.get(k, "").strip().lower() == nm.strip().lower() for k in todos):
        b += " coletivo"
    if re.search(r"RUN OFF", nm, re.I):
        b += " (em extinção)"
    return b


# ---------------------------------------------------------------- download
def assinatura_remota():
    try:
        req = urllib.request.Request(URL_SES, headers=UA, method="HEAD")
        with urllib.request.urlopen(req, timeout=60) as r:
            return f"{r.headers.get('Content-Length')}|{r.headers.get('Last-Modified')}"
    except Exception as e:
        log("não consegui consultar o arquivo da SUSEP:", e)
        return None


def baixar(destino):
    log("baixando", URL_SES)
    for tent in range(4):
        try:
            req = urllib.request.Request(URL_SES, headers=UA)
            with urllib.request.urlopen(req, timeout=900) as r, open(destino, "wb") as f:
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    f.write(b)
            zipfile.ZipFile(destino).namelist()
            log("baixado:", round(os.path.getsize(destino) / 1e6), "MB")
            return
        except Exception as e:
            log("falhou:", e)
            time.sleep(30 * (tent + 1))
    raise SystemExit("Não consegui baixar a base da SUSEP.")


# ---------------------------------------------------------------- leitura
def menos_meses(m, k):
    y, mm = int(m[:4]), int(m[4:])
    t = y * 12 + (mm - 1) - k
    return f"{t // 12}{t % 12 + 1:02d}"


def processar(caminho):
    zf = zipfile.ZipFile(caminho)
    nomes_zip = sorted(n.split("/")[-1] for n in zf.namelist())
    log("arquivos no zip:", ", ".join(nomes_zip))
    diag = {"arquivos": nomes_zip, "cabecalhos": {}, "dicionarios": {}}
    # cabeçalho e 3 linhas de cada CSV (para saber o que mais existe na base)
    for n in zf.namelist():
        if not n.lower().endswith((".csv", ".txt")):
            continue
        linhas = []
        try:
            txt = io.TextIOWrapper(zf.open(n), encoding="cp1252", newline="")
            for _, r in zip(range(4), csv.reader(txt, delimiter=";")):
                linhas.append(r)
        except Exception as e:
            linhas.append([f"erro: {e}"])
        diag["cabecalhos"][n.split("/")[-1]] = linhas
        # qualquer tabela que pareça um dicionário de contas vai inteira (até 3 mil linhas)
        if re.search(r"campo|conta|cmp|plano|descr", n, re.I) and "balanco" not in n.lower():
            try:
                txt = io.TextIOWrapper(zf.open(n), encoding="cp1252", newline="")
                rd = csv.reader(txt, delimiter=";")
                diag["dicionarios"][n.split("/")[-1]] = [r for _, r in zip(range(3000), rd)]
            except Exception as e:
                diag["dicionarios"][n.split("/")[-1]] = [[f"erro: {e}"]]

    cab, rd = ler(zf, "Ses_cias.csv")
    ic, inn = cab.index("coenti"), cab.index("noenti")
    nome_cia = {r[ic].strip(): r[inn].strip() for r in rd if len(r) > max(ic, inn)}
    cab, rd = ler(zf, "Ses_ramos.csv")
    ir, irn = cab.index("coramo"), cab.index("noramo")
    nome_ramo = {r[ir].strip(): r[irn].strip() for r in rd if len(r) > max(ir, irn)}

    grupo_de, grupo_nome = {}, {}
    g = ler(zf, "Ses_grupos_economicos.csv")
    if g:
        cab, rd = g
        k = {c: cab.index(c) for c in ("damesano", "coenti", "cogrupo", "nogrupo") if c in cab}
        ultimo = {}
        for r in rd:
            try:
                m, c, cg, ng = (r[k["damesano"]].strip(), r[k["coenti"]].strip(), r[k["cogrupo"]].strip(), r[k["nogrupo"]].strip())
            except (IndexError, KeyError):
                continue
            if c and (c not in ultimo or m > ultimo[c][0]):
                ultimo[c] = (m, cg, ng)
        for c, (m, cg, ng) in ultimo.items():
            if cg not in SEM_GRUPO and "OUTROS GRUPOS" not in ng.upper() and "INDEPENDENTE" not in ng.upper():
                grupo_de[c] = "g:" + cg
                grupo_nome["g:" + cg] = ng

    # produção: (mês, empresa, ramo) -> [emitido, ganho, sinistro]
    cab, rd = ler(zf, "Ses_seguros.csv")
    falta = [c for c in ["damesano", "coenti", "coramo", *MEDIDAS.values()] if c not in cab]
    if falta:
        raise SystemExit("Colunas ausentes em Ses_seguros.csv: " + ", ".join(falta) + " | colunas: " + ", ".join(cab))
    im, ie, ira = cab.index("damesano"), cab.index("coenti"), cab.index("coramo")
    idx = [cab.index(v) for v in MEDIDAS.values()]
    ag = defaultdict(lambda: [0.0, 0.0, 0.0])
    n = 0
    for r in rd:
        n += 1
        try:
            m = r[im].strip()
            if m < DESDE:
                continue
            a = ag[(m, r[ie].strip(), r[ira].strip())]
            for j, i in enumerate(idx):
                a[j] += num(r[i])
        except IndexError:
            continue
    log(f"Ses_seguros: {n:,} linhas, {len(ag):,} combinações")
    meses = sorted({k[0] for k in ag})

    # balanço: contas conhecidas de todas as empresas + todas as contas do mercado no último mês (diagnóstico)
    bal = defaultdict(lambda: defaultdict(float))
    todas_ult = defaultdict(lambda: defaultdict(float))   # conta -> empresa -> valor no último mês
    b = ler(zf, "Ses_Balanco.csv")
    if not b:
        raise SystemExit("Ses_Balanco.csv não veio no zip.")
    cab, rd = b
    diag["balanco_colunas"] = cab
    kb = {c: cab.index(c) for c in ("damesano", "coenti", "cmpid", "valor")}
    ult_bal = None
    linhas_bal = []
    for r in rd:
        try:
            m = r[kb["damesano"]].strip()
            if m < "201812":
                continue
            conta, c, v = r[kb["cmpid"]].strip(), r[kb["coenti"]].strip(), num(r[kb["valor"]])
        except IndexError:
            continue
        if conta in CONTAS:
            bal[(m, c)][CONTAS[conta]] += v
        if ult_bal is None or m > ult_bal:
            ult_bal = m
            linhas_bal = []
        if m == ult_bal:
            linhas_bal.append((conta, c, v))
    for conta, c, v in linhas_bal:
        todas_ult[conta][c] += v
    diag["balanco_ultimo_mes"] = ult_bal
    return dict(nome_cia=nome_cia, nome_ramo=nome_ramo, grupo_de=grupo_de, grupo_nome=grupo_nome,
                ag=ag, meses=meses, bal=bal, todas_ult=todas_ult, diag=diag)


# ---------------------------------------------------------------- montagem
def montar(S, assinatura):
    amig = nomes_amigaveis()
    meses = S["meses"]
    ult = meses[-1]
    mi = {m: i for i, m in enumerate(meses)}
    n = len(meses)
    mes_num = int(ult[4:])
    ano_ult = int(ult[:4])

    # ramos e linhas
    ramo_linha = {}
    for (_, _, r) in S["ag"]:
        if r not in ramo_linha:
            ramo_linha[r] = linha_do_ramo(r, S["nome_ramo"].get(r, ""))

    # janelas: k = 0 é o período de 12 meses terminado no último mês; k = 1 é um ano antes...
    def janela_12m(k):
        fim = n - 12 * k
        return set(range(max(fim - 12, 0), fim)) if fim - 12 >= 0 else None
    janelas = [janela_12m(k) for k in range(ANOS_HIST)]
    ytd = set(range(n - mes_num, n))
    ytd0 = set(range(n - mes_num - 12, n - 12)) if n - mes_num - 12 >= 0 else set()

    def vazio():
        return [0.0] * (2 + ANOS_HIST)   # [ytd0, ytd, t0, t1, ... t5]

    def soma(acc, i_mes, v):
        if i_mes in ytd0:
            acc[0] += v
        if i_mes in ytd:
            acc[1] += v
        for k, jan in enumerate(janelas):
            if jan is not None and i_mes in jan:
                acc[2 + k] += v

    merc_mes = defaultdict(lambda: [0.0] * n)          # linha -> série mensal do prêmio emitido
    ramo_acc = defaultdict(vazio)                      # ramo -> emitido
    ramo_gs = defaultdict(lambda: [0.0, 0.0, set()])   # ramo -> ganho 12m, sinistro 12m, empresas
    cia_acc = defaultdict(lambda: defaultdict(vazio))  # empresa -> linha -> emitido
    cia_gs = defaultdict(lambda: [0.0, 0.0])           # empresa -> ganho 12m, sinistro 12m (sem previdência)
    for (m, c, r), (e, gan, sin) in S["ag"].items():
        lid = ramo_linha.get(r)
        if not lid:
            continue
        i = mi[m]
        merc_mes[lid][i] += e
        soma(ramo_acc[r], i, e)
        soma(cia_acc[c][lid], i, e)
        if janelas[0] and i in janelas[0]:
            ramo_gs[r][0] += gan
            ramo_gs[r][1] += sin
            if e:
                ramo_gs[r][2].add(c)
            if lid != PREV[0]:
                cia_gs[c][0] += gan
                cia_gs[c][1] += sin

    mil = lambda x: round(x / 1000)
    linhas = [[l[0], l[1]] for l in LINHAS] + [list(PREV)]
    mercado = {lid: [mil(v) for v in merc_mes.get(lid, [0.0] * n)] for lid, _ in linhas}
    ramos = []
    for r, acc in ramo_acc.items():
        if not any(acc):
            continue
        gs = ramo_gs[r]
        ramos.append([r, nome_ramo_bonito(r, S["nome_ramo"].get(r, r), S["nome_ramo"]), ramo_linha[r],
                      [mil(x) for x in acc], mil(gs[0]), mil(gs[1]), len(gs[2])])
    ramos.sort(key=lambda x: -x[3][2])

    # grupos
    grupos = {}

    def gid_de(c):
        g = S["grupo_de"].get(c)
        if g:
            bruto = S["grupo_nome"][g]
            nome = amig.get(bruto.lower(), limpa_nome(bruto))
        else:
            g = "c:" + c
            nome = limpa_nome(S["nome_cia"].get(c, c))
        if g.lower() in amig:
            nome = amig[g.lower()]
        grupos.setdefault(g, nome)
        return g

    # balanço por empresa
    bal = S["bal"]
    bmeses = sorted({m for (m, _) in bal})
    b_ult = bmeses[-1] if bmeses else None
    mb = int(b_ult[4:]) if b_ult else 12
    b_ant = menos_meses(b_ult, 12) if b_ult else None

    def item(m, c, k):
        return bal.get((m, c), {}).get(k, 0.0)

    produz = {c for c in cia_acc if any(any(v) for v in cia_acc[c].values())}
    universo = set(produz)
    # empresas sem prêmio mas dentro de um grupo que tem prêmio (ex.: capitalização e previdência do grupo)
    grupos_com_premio = {S["grupo_de"].get(c) for c in produz if S["grupo_de"].get(c)}
    for (m, c) in bal:
        if m == b_ult and S["grupo_de"].get(c) in grupos_com_premio:
            universo.add(c)

    cias = []
    for c in sorted(universo):
        g = gid_de(c)
        reg = {"c": c, "n": limpa_nome(S["nome_cia"].get(c, c)), "g": g}
        if b_ult and (b_ult, c) in bal:
            reg["b"] = {
                "l": mil(item(b_ult, c, "l")), "l0": mil(item(b_ant, c, "l")),
                "pg": mil(item(b_ult, c, "pg")), "pg0": mil(item(b_ant, c, "pg")),
                "pe": mil(item(b_ult, c, "pe")), "pl": mil(item(b_ult, c, "pl")),
                "ress": mil(item(b_ult, c, "ress")),
                "pgr": mil(sum(item(b_ult, c, k) for k in PGR)), "pgr0": mil(sum(item(b_ant, c, k) for k in PGR)),
                "rp": mil(item(b_ult, c, "rp")), "rp0": mil(item(b_ant, c, "rp")),
                "la": {str(a): mil(item(f"{a}12", c, "l")) for a in range(2019, int(b_ult[:4])) if (f"{a}12", c) in bal},
            }
        e = {lid: [mil(x) for x in acc] for lid, acc in cia_acc.get(c, {}).items() if any(acc)}
        if e:
            reg["e"] = e
        gs = cia_gs.get(c)
        if gs and (gs[0] or gs[1]):
            reg["s"] = [mil(gs[0]), mil(gs[1])]
        cias.append(reg)

    # nomes repetidos entre grupos: acrescenta o código
    cont = defaultdict(int)
    for nome in grupos.values():
        cont[nome.lower()] += 1
    for g, nome in list(grupos.items()):
        if cont[nome.lower()] > 1 and g.startswith("c:"):
            grupos[g] = f"{nome} · {g[2:]}"

    out = {
        "atualizado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fonte": "SUSEP, Sistema de Estatísticas (SES), BaseCompleta",
        "assinatura": assinatura,
        "ses_ate": ult,
        "balanco_ate": b_ult,
        "meses": [meses[0], ult],
        "janelas": ANOS_HIST,
        "linhas": linhas,
        "mercado": mercado,
        "ramos": ramos,
        "grupos": sorted([[g, nm] for g, nm in grupos.items()], key=lambda x: x[1]),
        "cias": cias,
    }

    # diagnóstico: todas as contas do balanço no último mês (soma do mercado e algumas empresas de exemplo)
    diag = S["diag"]
    tu = S["todas_ult"]
    diag["contas_mercado"] = sorted([[k, mil(sum(v.values())), len(v)] for k, v in tu.items()], key=lambda x: -abs(x[1]))
    exemplos = {}
    for c, nm in S["nome_cia"].items():
        if re.search(r"TOKIO|POTTENCIAL|XP VIDA|SUL ?AM[EÉ]RICA SEGUROS DE PESSOAS|BRASILPREV|CAIXA VIDA|ICATU SEGUROS|JUNTO|AIG|SUHAI|FAIRFAX|LIBERTY|BRADESCO|MAPFRE|PORTO SEGURO CIA|ALLIANZ|HDI|YELUM|SANCOR|EZZE|ZURICH|ESSOR", nm, re.I):
            vals = {k: mil(v[c]) for k, v in tu.items() if c in v and v[c]}
            if vals:
                exemplos[f"{c} {nm}"] = vals
    diag["contas_exemplos"] = exemplos
    diag["ses_ate"] = ult
    return out, diag


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip")
    ap.add_argument("--forcar", action="store_true")
    a = ap.parse_args()
    DADOS.mkdir(parents=True, exist_ok=True)
    anterior = None
    if SAIDA.exists():
        try:
            anterior = json.loads(SAIDA.read_text(encoding="utf-8")).get("assinatura")
        except Exception:
            pass
    if a.zip:
        caminho, assin = a.zip, "manual"
    else:
        assin = assinatura_remota()
        if assin and assin == anterior and not a.forcar:
            log("A base da SUSEP não mudou desde a última rodada. Nada a fazer.")
            return
        tmp = tempfile.mkdtemp()
        caminho = os.path.join(tmp, "BaseCompleta.zip")
        baixar(caminho)
    S = processar(caminho)
    out, diag = montar(S, assin)
    SAIDA.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    DIAG.write_text(json.dumps(diag, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"seguros.json: {SAIDA.stat().st_size / 1e3:.0f} KB, dados até {out['ses_ate']}, balanço até {out['balanco_ate']}")


if __name__ == "__main__":
    main()
