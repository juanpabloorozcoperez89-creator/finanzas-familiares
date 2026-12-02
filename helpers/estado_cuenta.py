"""
Estados de cuenta de tarjeta (Banco Industrial · "Detalle de movimientos").

Lee los PDF / XLS que descarga la Banca en Línea, clasifica cada movimiento,
reconstruye la cadena de saldos corte a corte y proyecta cuándo se liquida la deuda.

No depende de Streamlit: se puede usar desde scripts o pruebas.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable, List, Optional

import pandas as pd


# ============ CLASIFICACIÓN ============

# Orden importa: la primera regla que coincide gana.
_REGLAS = [
    ("INTERES",        r"INTER/DEVENGADO"),
    ("MORA",           r"INTERES MORATORIO|IVA-INT/MORATORIO"),
    ("GESTION_COBRO",  r"GESTION DE COBRO|GESTION DE$"),
    ("IVA",            r"^IVA"),
    ("CUOTA_FIN",      r"FIN/CT"),
    ("CUOTA_ANUAL",    r"CUOTA ANUAL|MEMBRESIA"),
    ("SEGURO",         r"CERO RIESGO|SEGURO|PROTECCION"),
    ("COMISION",       r"BIMOVIL|COMISION|CARGO POR|RECARGO|SOBREGIRO|EXCESO"),
]

CATEGORIAS = {
    "INTERES":       "Intereses",
    "IVA":           "IVA sobre intereses",
    "MORA":          "Interés moratorio",
    "GESTION_COBRO": "Gestión de cobro",
    "CUOTA_FIN":     "Cuota extrafinanciamiento",
    "CUOTA_ANUAL":   "Cuota anual",
    "SEGURO":        "Seguro (Cero Riesgo)",
    "COMISION":      "Comisiones",
    "COMPRA":        "Compras / consumos",
    "PAGO":          "Pagos",
}

# Cargos que son puro costo financiero (no compran nada)
COSTO_FINANCIERO = ["INTERES", "IVA", "MORA", "GESTION_COBRO", "CUOTA_ANUAL", "SEGURO", "COMISION"]
# Cargos que suman deuda pero no son "costo" del crédito revolvente
OTROS_CARGOS = ["CUOTA_FIN", "COMPRA"]


def clasificar(tipo: str, comercio: str) -> str:
    tipo = (tipo or "").upper()
    comercio = (comercio or "").upper().strip()
    if "PAGO" in tipo or "ABONO" in tipo or "CREDITO" in tipo or "NOTA C" in tipo:
        return "PAGO"
    for cat, patron in _REGLAS:
        if re.search(patron, comercio):
            return cat
    return "COMPRA"


# ============ MODELO ============

@dataclass
class Movimiento:
    fecha: Optional[date]          # None para cargos sin fecha (00/00/0000)
    tipo: str
    doc: str
    comercio: str
    valor: float                   # con signo: + aumenta deuda, − la reduce
    saldo: float
    categoria: str = ""

    def __post_init__(self):
        if not self.categoria:
            self.categoria = clasificar(self.tipo, self.comercio)


@dataclass
class EstadoCuenta:
    archivo: str
    tarjeta: str = ""
    limite: Optional[float] = None
    disponible: Optional[float] = None
    saldo_mora: Optional[float] = None
    pago_minimo: Optional[float] = None
    fecha_pago: Optional[date] = None
    fecha_corte: Optional[date] = None
    movimientos: List[Movimiento] = field(default_factory=list)
    saldo_final: Optional[float] = None
    periodo_corte: Optional[date] = None   # fecha de corte que CIERRA este periodo

    @property
    def saldo_inicial(self) -> Optional[float]:
        if not self.movimientos:
            return None
        m = self.movimientos[0]
        return round(m.saldo - m.valor, 2)


# ============ PARSEO ============

_MONTO = r"-?[\d,]+\.\d{2}"
_RE_LINEA = re.compile(
    rf"^(\d{{2}}/\d{{2}}/\d{{4}})\s+(DEBITO|CREDITO|PAGO\s+\w+|NOTA\s+\w+|[A-Z]+(?:\s[A-Z]+)?)\s+(\d{{5,}})\s*(.*?)\s*Q\.\s*({_MONTO})\s+Q\.\s*({_MONTO})\s*$"
)


def _num(s) -> Optional[float]:
    if s is None:
        return None
    s = str(s).replace("Q.", "").replace("Q", "").replace(",", "").strip()
    if not s or s.lower() == "nan":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _fecha(s) -> Optional[date]:
    s = str(s or "").strip()
    if not s or s.startswith("00/00"):
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _encabezado(texto: str, ec: EstadoCuenta):
    def busca(etiqueta):
        m = re.search(etiqueta + r"\s*:?\s*(Q\.\s*" + _MONTO + r"|\d{2}/\d{2}/\d{4})", texto)
        return m.group(1) if m else None

    ec.limite = _num(busca(r"L[ÍI]MITE CR[ÉE]DITO"))
    ec.disponible = _num(busca(r"L[ÍI]MITE DISPONIBLE"))
    ec.saldo_mora = _num(busca(r"SALDO MORA"))
    ec.pago_minimo = _num(busca(r"PAGO M[ÍI]NIMO"))
    ec.fecha_pago = _fecha(busca(r"FECHA DE PAGO"))
    ec.fecha_corte = _fecha(busca(r"FECHA DE CORTE"))
    m = re.search(r"(\d{4}-X{4}-X{4}-\d{4})", texto)
    ec.tarjeta = m.group(1) if m else ""
    m = re.search(r"Saldo al final de Mes Anterior[^:]*:\s*Q\.\s*(" + _MONTO + ")", texto)
    ec.saldo_final = _num(m.group(1)) if m else None


def _firmar(movs_crudos: list) -> List[Movimiento]:
    """
    Convierte (fecha, tipo, doc, comercio, valor_abs, saldo) a movimientos con signo.
    El signo se deduce de la cadena de saldos (más confiable que el tipo).
    """
    out: List[Movimiento] = []
    saldo_prev = None
    for fecha, tipo, doc, comercio, valor, saldo in movs_crudos:
        es_pago = clasificar(tipo, comercio) == "PAGO"
        if saldo_prev is None:
            signo = -1 if es_pago else 1
        else:
            delta = round(saldo - saldo_prev, 2)
            if abs(abs(delta) - valor) < 0.015:
                signo = 1 if delta > 0 else -1
            else:
                signo = -1 if es_pago else 1
        out.append(Movimiento(fecha, tipo.strip(), doc, comercio.strip(), round(signo * valor, 2), saldo))
        saldo_prev = saldo
    return out


def parse_pdf(data: bytes, archivo: str = "") -> EstadoCuenta:
    import pdfplumber

    ec = EstadoCuenta(archivo=archivo)
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        texto = "\n".join((p.extract_text() or "") for p in pdf.pages)
    _encabezado(texto, ec)
    crudos = []
    for linea in texto.splitlines():
        m = _RE_LINEA.match(linea.strip())
        if not m:
            continue
        f, tipo, doc, comercio, valor, saldo = m.groups()
        crudos.append((_fecha(f), tipo, doc, comercio, abs(_num(valor)), _num(saldo)))
    ec.movimientos = _firmar(crudos)
    _asignar_periodo(ec)
    return ec


def parse_xls(data: bytes, archivo: str = "") -> EstadoCuenta:
    ec = EstadoCuenta(archivo=archivo)
    try:
        raw = pd.read_excel(io.BytesIO(data), header=None, dtype=str)
    except Exception:
        # Algunos bancos exportan HTML con extensión .xls
        raw = pd.read_html(io.BytesIO(data))[0].astype(str)
    raw = raw.fillna("")
    texto = "\n".join(" ".join(c for c in fila if c and c != "nan") for fila in raw.values.tolist())
    _encabezado(texto, ec)

    # Ubicar fila de encabezados de la tabla
    hdr_idx, cols = None, {}
    for i, fila in raw.iterrows():
        vals = [str(v).strip().upper() for v in fila.tolist()]
        if "FECHA" in vals and any(v.startswith("VALOR") for v in vals):
            hdr_idx = i
            for j, v in enumerate(vals):
                if v == "FECHA": cols["fecha"] = j
                elif v.startswith("TIPO"): cols["tipo"] = j
                elif v.startswith("NO. DOC"): cols["doc"] = j
                elif v.startswith("COMERCIO"): cols["comercio"] = j
                elif v.startswith("VALOR"): cols["valor"] = j
                elif v.startswith("SALDO"): cols["saldo"] = j
            break
    if hdr_idx is None:
        raise ValueError("No encontré la tabla de movimientos en el XLS.")

    crudos = []
    for _, fila in raw.iloc[hdr_idx + 1:].iterrows():
        f = str(fila.iloc[cols["fecha"]]).strip()
        if not re.match(r"\d{2}/\d{2}/\d{4}", f):
            continue
        valor = _num(fila.iloc[cols["valor"]])
        saldo = _num(fila.iloc[cols["saldo"]])
        if valor is None or saldo is None:
            continue
        crudos.append((
            _fecha(f),
            str(fila.iloc[cols.get("tipo", 0)]).strip(),
            str(fila.iloc[cols.get("doc", 0)]).strip(),
            str(fila.iloc[cols.get("comercio", 0)]).strip(),
            abs(valor), saldo,
        ))
    ec.movimientos = _firmar(crudos)
    _asignar_periodo(ec)
    return ec


def parse_archivo(data: bytes, archivo: str) -> EstadoCuenta:
    nombre = archivo.lower()
    if nombre.endswith(".pdf") or data[:4] == b"%PDF":
        return parse_pdf(data, archivo)
    if nombre.endswith((".xls", ".xlsx")):
        return parse_xls(data, archivo)
    raise ValueError(f"Formato no soportado: {archivo}")


def _asignar_periodo(ec: EstadoCuenta):
    """La fecha de corte que cierra el periodo = primer día de corte ≥ último movimiento fechado."""
    dia = ec.fecha_corte.day if ec.fecha_corte else 11
    fechas = [m.fecha for m in ec.movimientos if m.fecha]
    if not fechas:
        return
    ult = max(fechas)
    corte = _dia_en_mes(ult.year, ult.month, dia)
    if corte < ult:
        corte = _sumar_mes(corte, dia)
    ec.periodo_corte = corte


def _dia_en_mes(y: int, m: int, d: int) -> date:
    import calendar
    return date(y, m, min(d, calendar.monthrange(y, m)[1]))


def _sumar_mes(f: date, dia: int) -> date:
    y, m = (f.year + 1, 1) if f.month == 12 else (f.year, f.month + 1)
    return _dia_en_mes(y, m, dia)


# ============ TABLAS ============

COLS_MOV = ["periodo_corte", "fecha", "tipo", "doc", "comercio", "categoria", "valor", "saldo", "archivo"]


def estados_a_df(estados: Iterable[EstadoCuenta]) -> pd.DataFrame:
    filas = []
    for ec in estados:
        for m in ec.movimientos:
            filas.append({
                "periodo_corte": ec.periodo_corte,
                "fecha": m.fecha,
                "tipo": m.tipo,
                "doc": m.doc,
                "comercio": m.comercio,
                "categoria": m.categoria,
                "valor": m.valor,
                "saldo": m.saldo,
                "archivo": ec.archivo,
            })
    df = pd.DataFrame(filas, columns=COLS_MOV)
    return consolidar_por_periodo(normalizar_movs(df))


def consolidar_por_periodo(df: pd.DataFrame) -> pd.DataFrame:
    """
    Cada archivo del banco es una FOTO COMPLETA de un periodo. Si el mismo periodo llega en
    varios archivos (p. ej. uno bajado a medio mes y el estado ya cerrado), se queda SOLO el
    archivo con más movimientos; si empatan, el último. Así un mismo pago nunca se cuenta dos veces
    (el banco a veces registra el interés antes que el pago y cambia el saldo de la línea).
    """
    if df.empty or "archivo" not in df:
        return df
    df = df.copy()
    df["_pos"] = range(len(df))
    conteo = (df.groupby(["periodo_corte", "archivo"], sort=False)
                .agg(n=("_pos", "size"), ult=("_pos", "max")).reset_index())
    mejor = conteo.sort_values(["periodo_corte", "n", "ult"]).groupby("periodo_corte").tail(1)
    clave = set(zip(mejor["periodo_corte"], mejor["archivo"]))
    df = df[[ (p, a) in clave for p, a in zip(df["periodo_corte"], df["archivo"]) ]]
    return df.sort_values(["periodo_corte", "_pos"]).drop(columns="_pos").reset_index(drop=True)


def normalizar_movs(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=COLS_MOV)
    df = df.copy()
    df["periodo_corte"] = pd.to_datetime(df["periodo_corte"], errors="coerce")
    df["fecha"] = pd.to_datetime(df["fecha"], errors="coerce")
    df["valor"] = pd.to_numeric(df["valor"], errors="coerce").fillna(0.0)
    df["saldo"] = pd.to_numeric(df["saldo"], errors="coerce")
    df["doc"] = df["doc"].astype(str).str.zfill(7)
    df["tipo"] = df["tipo"].fillna("").astype(str)
    df["comercio"] = df["comercio"].fillna("").astype(str)
    cats = df["categoria"].fillna("").astype(str) if "categoria" in df else pd.Series("", index=df.index)
    df["categoria"] = [c if c in CATEGORIAS else clasificar(t, co)
                       for c, t, co in zip(cats, df["tipo"], df["comercio"])]
    df["_orden"] = range(len(df))
    df = df.drop_duplicates(subset=["periodo_corte", "doc", "valor", "saldo"], keep="first")
    return df.sort_values(["periodo_corte", "_orden"]).drop(columns="_orden").reset_index(drop=True)


def resumen_periodos(movs: pd.DataFrame) -> pd.DataFrame:
    """
    Una fila por corte: saldo inicial, cada tipo de cargo, pagos, saldo final y
    cuánto de lo pagado realmente bajó la deuda.
    """
    if movs.empty:
        return pd.DataFrame()
    filas = []
    for corte, g in movs.groupby("periodo_corte", sort=True):
        g = g.reset_index(drop=True)
        ini = round(g.iloc[0]["saldo"] - g.iloc[0]["valor"], 2)
        fin = round(g.iloc[-1]["saldo"], 2)
        por_cat = g.groupby("categoria")["valor"].sum()
        fila = {"corte": corte, "saldo_inicial": ini}
        for cat in CATEGORIAS:
            fila[cat] = round(float(por_cat.get(cat, 0.0)), 2)
        fila["PAGO"] = -fila["PAGO"]  # pagos en positivo
        fila["costo_financiero"] = round(sum(fila[c] for c in COSTO_FINANCIERO), 2)
        fila["cargos_totales"] = round(fila["costo_financiero"] + sum(fila[c] for c in OTROS_CARGOS), 2)
        fila["saldo_final"] = fin
        fila["reduccion"] = round(ini - fin, 2)
        fila["cuadra"] = abs(ini + fila["cargos_totales"] - fila["PAGO"] - fin) < 0.02
        fila["pct_pago_a_deuda"] = (fila["reduccion"] / fila["PAGO"]) if fila["PAGO"] else None
        fila["pct_pago_a_costo"] = (fila["costo_financiero"] / fila["PAGO"]) if fila["PAGO"] else None
        pagos = g[g["categoria"] == "PAGO"]
        fila["n_pagos"] = len(pagos)
        fila["fecha_ult_pago"] = pagos["fecha"].max() if not pagos.empty else pd.NaT
        filas.append(fila)
    res = pd.DataFrame(filas)
    # ¿Los cortes encadenan? (saldo final de uno = saldo inicial del siguiente)
    res["encadena"] = (res["saldo_inicial"] - res["saldo_final"].shift(1)).abs().fillna(0) < 0.02
    return res


# ============ TASA Y PROYECCIÓN ============

def tasa_efectiva_mensual(resumen: pd.DataFrame, ultimos: int = 4) -> Optional[float]:
    """
    Tasa mensual efectiva observada (interés + IVA) sobre el saldo inicial del corte.
    Usa los últimos N cortes sin mora para no inflarla.
    """
    if resumen.empty:
        return None
    r = resumen[(resumen["saldo_inicial"] > 0) & (resumen["INTERES"] > 0)].copy()
    if r.empty:
        return None
    r["tasa"] = (r["INTERES"] + r["IVA"]) / r["saldo_inicial"]
    return float(r.tail(ultimos)["tasa"].median())


@dataclass
class Escenario:
    pago_mensual: float
    meses: int
    liquidado: bool
    fecha_liquidacion: Optional[date]
    total_pagado: float
    total_intereses: float
    total_cuotas_fin: float
    tabla: pd.DataFrame


# ============ MODELO DIARIO (calibrado con los cortes reales) ============

def saldos_diarios(movs: pd.DataFrame, resumen: pd.DataFrame) -> dict:
    """
    {corte: Series(saldo por día)} para cada ciclo cerrado: del día siguiente al corte anterior
    hasta el día del corte (inclusive), aplicando cada movimiento en su fecha.
    El interés del propio ciclo NO entra (el banco lo carga al cerrar).
    """
    out = {}
    cortes = list(resumen["corte"])
    for i, c in enumerate(cortes):
        ini = (cortes[i - 1] if i > 0 else c - pd.DateOffset(months=1)) + pd.Timedelta(days=1)
        g = movs[(movs["periodo_corte"] == c) & movs["fecha"].notna()]
        por_dia = g.groupby("fecha")["valor"].sum()
        dias = pd.date_range(ini, c)
        saldo0 = float(resumen.iloc[i]["saldo_inicial"])
        out[c] = saldo0 + por_dia.reindex(dias, fill_value=0.0).cumsum()
    return out


def calibrar_tasa_diaria(movs: pd.DataFrame, resumen: pd.DataFrame, ultimos: int = 6):
    """
    Tasa diaria que usa el banco: interés (con IVA) ÷ suma de saldos diarios del ciclo.
    Devuelve (tasa_diaria, tabla de precisión por corte). Usa la mediana de los últimos N cortes.
    """
    sd = saldos_diarios(movs, resumen)
    filas = []
    for _, r in resumen.iterrows():
        serie = sd.get(r["corte"])
        interes = float(r["INTERES"] + r["IVA"])
        if serie is None or interes <= 0:
            continue
        filas.append({"corte": r["corte"], "dias": len(serie), "saldo_promedio": float(serie.mean()),
                      "suma_saldos": float(serie.sum()), "interes_real": interes,
                      "tasa_diaria": interes / float(serie.sum())})
    t = pd.DataFrame(filas)
    if t.empty:
        return None, t
    tasa = float(t.tail(ultimos)["tasa_diaria"].median())
    t["interes_modelo"] = (t["suma_saldos"] * tasa).round(2)
    t["error"] = (t["interes_modelo"] - t["interes_real"]).round(2)
    t["error_pct"] = t["error"] / t["interes_real"]
    return tasa, t


def cargos_anuales_detectados(movs: pd.DataFrame, meses: int = 12) -> list:
    """
    Cargos que en los últimos 12 cortes aparecieron UNA sola vez (anualidad, seguros, comisiones):
    se proyectan una vez al año en la misma fecha. [(mes, dia, monto, nombre)]
    """
    if movs.empty:
        return []
    cortes = sorted(movs["periodo_corte"].dropna().unique())[-meses:]
    m = movs[movs["periodo_corte"].isin(cortes) & movs["categoria"].isin(["CUOTA_ANUAL", "SEGURO", "COMISION"])
             & movs["fecha"].notna()]
    out = []
    for nombre, g in m.groupby("comercio"):
        if len(g) == 1:
            f = g.iloc[0]["fecha"]
            out.append((int(f.month), int(f.day), float(g.iloc[0]["valor"]), nombre))
    return out


def _fecha_en_ciclo(dia_pago: int, ini_excl: date, fin_incl: date) -> date:
    """Fecha del día `dia_pago` dentro del ciclo (ini_excl, fin_incl]."""
    for y, mth in [(ini_excl.year, ini_excl.month), (fin_incl.year, fin_incl.month)]:
        d = _dia_en_mes(y, mth, dia_pago)
        if ini_excl < d <= fin_incl:
            return d
    return fin_incl


def _ciclo_diario(s0, ini_excl, fin_incl, eventos, tasa_diaria):
    """Saldo final del ciclo e interés diario. eventos = [(fecha, valor)] (+cargo, −pago)."""
    dias = pd.date_range(ini_excl + timedelta(days=1), fin_incl)
    por_dia = {}
    for d, v in eventos:
        por_dia[pd.Timestamp(d)] = por_dia.get(pd.Timestamp(d), 0.0) + v
    bal, suma = s0, 0.0
    for d in dias:
        bal += por_dia.get(d, 0.0)
        suma += max(bal, 0.0)
    return bal, round(suma * tasa_diaria, 2)


def proyectar(
    saldo: float,
    pago_mensual: float,
    tasa: float,
    corte_actual: date,
    cuota_fin=0.0,
    cuotas_fin_restantes: Optional[int] = None,
    cargos_fijos_mes: float = 0.0,
    pagos_extra: Optional[dict] = None,
    max_meses: int = 120,
    pagado_mes1: float = 0.0,
    interes_mes1: Optional[float] = None,
    tasa_diaria: Optional[float] = None,
    dia_pago: int = 30,
    eventos_abiertos: Optional[list] = None,
    pagos_programados: Optional[list] = None,
    cargos_anuales: Optional[list] = None,
    hoy: Optional[date] = None,
) -> Escenario:
    """
    Simula corte a corte.
    • Con `tasa_diaria` (modo exacto): interés = tasa_diaria × suma de saldos de cada día del ciclo,
      igual que el banco. Cada pago cae en su fecha: los ya hechos en el ciclo abierto
      (`eventos_abiertos`), los `pagos_programados` [(fecha, monto)] y, en los ciclos sin pagos
      programados, el pago mensual el día `dia_pago`. Visacuotas el día del corte; cargos anuales
      en su fecha.
    • Sin `tasa_diaria`: modelo simple mensual (interés = tasa × saldo inicial).
    `cuota_fin` acepta una lista de planes [(monto, cuotas_restantes|None), ...].
    `pagos_extra` = {n_ciclo: monto} abonos extra (van el día de pago de ese ciclo).
    """
    pagos_extra = pagos_extra or {}
    if isinstance(cuota_fin, (list, tuple)):
        planes = [(float(m), r) for m, r in cuota_fin]
    else:
        planes = [(float(cuota_fin or 0.0), cuotas_fin_restantes)]
    dia = corte_actual.day
    filas, s, f = [], float(saldo), corte_actual
    tot_pag = tot_int = tot_fin = 0.0
    hoy = hoy or date.today()
    prog = sorted((pd.Timestamp(d).date(), float(m)) for d, m in (pagos_programados or []))
    abiertos = [(pd.Timestamp(d).date(), float(v)) for d, v in (eventos_abiertos or [])]

    for n in range(1, max_meses + 1):
        f_prev, f = f, _sumar_mes(f, dia)
        fin = round(sum(m for m, r in planes if r is None or n <= r), 2)

        if tasa_diaria is None:
            # ---------- modelo simple ----------
            interes = round(interes_mes1, 2) if (n == 1 and interes_mes1 is not None) else round(s * tasa, 2)
            cargos = cargos_fijos_mes
            deuda = s + interes + fin + cargos
            pago = pago_mensual + pagos_extra.get(n, 0.0)
            if n == 1:
                pago = max(pago, pagado_mes1)
            pago = min(pago, deuda)
            s_nuevo = round(deuda - pago, 2)
        else:
            # ---------- modelo diario exacto ----------
            eventos = []
            if n == 1:
                eventos += abiertos
            ya_pagado = -sum(v for _, v in eventos if v < 0)
            prog_c = [(d, m) for d, m in prog if f_prev < d <= f and (n > 1 or d > hoy)]
            eventos += [(d, -m) for d, m in prog_c]
            f_reg = _fecha_en_ciclo(dia_pago, f_prev, f)
            if n == 1 and f_reg <= hoy:
                f_reg = min(hoy + timedelta(days=1), f)
            if not prog_c:
                falta = pago_mensual - ya_pagado
                if falta > 0.005:
                    eventos.append((f_reg, -falta))
            if pagos_extra.get(n):
                eventos.append((f_reg, -float(pagos_extra[n])))
            cargos = cargos_fijos_mes
            for (mm, dd, monto, _nombre) in (cargos_anuales or []):
                for y in sorted({f_prev.year, f.year}):
                    fc = _dia_en_mes(y, mm, dd)
                    if f_prev < fc <= f:
                        eventos.append((fc, monto)); cargos += monto
            if cargos_fijos_mes:
                eventos.append((f, cargos_fijos_mes))
            if fin:
                eventos.append((f, fin))
            bal, interes = _ciclo_diario(s, f_prev, f, eventos, tasa_diaria)
            if n == 1 and interes_mes1 is not None:
                interes = round(interes_mes1, 2)
            s_nuevo = round(bal + interes, 2)
            # Si sobra pago, el último pago del ciclo se reduce a lo justo
            for _ in range(4):
                if s_nuevo >= -0.005:
                    break
                pagos_idx = [i for i, (d, v) in enumerate(eventos) if v < 0]
                if not pagos_idx:
                    break
                idx = max(pagos_idx, key=lambda i: eventos[i][0])
                d, v = eventos[idx]
                eventos[idx] = (d, min(0.0, v - s_nuevo))
                bal, interes = _ciclo_diario(s, f_prev, f, eventos, tasa_diaria)
                if n == 1 and interes_mes1 is not None:
                    interes = round(interes_mes1, 2)
                s_nuevo = round(bal + interes, 2)
            if abs(s_nuevo) < 0.05:
                s_nuevo = 0.0
            pago = round(-sum(v for _, v in eventos if v < 0), 2)

        filas.append({
            "mes": n, "corte": f, "saldo_inicial": round(s, 2), "interes": round(interes, 2),
            "cuota_fin": fin, "cargos": round(cargos, 2), "pago": round(pago, 2),
            "a_capital": round(pago - interes - fin - cargos, 2), "saldo_final": s_nuevo,
        })
        tot_pag += pago; tot_int += interes; tot_fin += fin
        s = s_nuevo
        if s <= 0.005:
            return Escenario(pago_mensual, n, True, f, round(tot_pag, 2), round(tot_int, 2),
                             round(tot_fin, 2), pd.DataFrame(filas))
        if pago <= interes + fin + cargos and n > 3:
            break  # el pago no alcanza ni para los cargos: nunca se liquida
    return Escenario(pago_mensual, len(filas), False, None, round(tot_pag, 2), round(tot_int, 2),
                     round(tot_fin, 2), pd.DataFrame(filas))


def pago_para_liquidar_en(saldo, meses, tasa, corte_actual, cuota_fin=0.0, cuotas_fin_restantes=None,
                          cargos_fijos_mes=0.0, **kw) -> float:
    """Pago mensual fijo mínimo para quedar en cero en `meses` cortes (búsqueda binaria)."""
    lo, hi = 0.0, saldo * 2 + 10_000
    for _ in range(45):
        mid = (lo + hi) / 2
        e = proyectar(saldo, mid, tasa, corte_actual, cuota_fin, cuotas_fin_restantes, cargos_fijos_mes,
                      max_meses=meses, **kw)
        if e.liquidado and e.meses <= meses:
            hi = mid
        else:
            lo = mid
    return round(hi + 0.005, 2)

