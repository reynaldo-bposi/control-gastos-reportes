"""
Vista "Conciliación" para el app de Control de Gastos (Streamlit).

Se integra al app.py existente reusando `mov`, `cuentas` y la conexión.
Solo depende de: streamlit, pandas, pdfplumber, gspread (via conectar_sheets).

Contiene 3 partes:
  1) parse_diners(): lee el PDF de Diners Club y lo normaliza.
  2) conciliar(): cruza el EECC contra los movimientos del app.
  3) render(): dibuja la vista y el flujo completo.

Parsers por banco (Diners y BCP), aislados en el registro BANCOS para
sumar más bancos sin tocar el motor de cruce ni la vista.
"""
import re
import html as _html
from datetime import datetime, timedelta
from itertools import combinations

import pandas as pd
import pdfplumber
import streamlit as st

# ══════════════════════════════════════════
# 1) PARSER — DINERS CLUB
# ══════════════════════════════════════════

MESES = {'ENE': 1, 'JAN': 1, 'FEB': 2, 'MAR': 3, 'ABR': 4, 'APR': 4, 'MAY': 5,
         'JUN': 6, 'JUL': 7, 'AGO': 8, 'AUG': 8, 'SET': 9, 'SEP': 9, 'OCT': 10,
         'NOV': 11, 'DIC': 12, 'DEC': 12}
X_SPLIT = 525.0  # separa columna SOLES (izq) de DOLARES (der) por coordenada x
FECHA_RE = re.compile(r'^(\d{2})\s+([A-Z]{3})\s+(\d{2})\s+([A-Z]{3})\s+(.*)$')
MONTO_RE = re.compile(r'^-?[\d,]+\.\d{2}$')
CUOTA_RE = re.compile(r'\((\d{2})/(\d{2})\)')
SECCIONES = {
    'PAGOS/ABONOS': 'pago',
    'CONSUMOS REVOLVENTES': 'consumo_revolvente',
    'CONSUMOS EN CUOTAS': 'consumo_cuota',
    'COMISIONES Y OTROS CARGOS': 'comision',
}


def _fecha(dd, mmm, anio):
    return f"{int(dd):02d}/{MESES.get(mmm, 0):02d}/{anio}"


def _lineas(page, tol=3):
    grupos = {}
    for w in page.extract_words():
        grupos.setdefault(round(w['top'] / tol), []).append(w)
    return [sorted(grupos[k], key=lambda x: x['x0']) for k in sorted(grupos)]


def parse_diners(pdf_source, anio=None):
    filas, seccion = [], None
    with pdfplumber.open(pdf_source) as pdf:
        if anio is None:
            txt0 = pdf.pages[0].extract_text() or ""
            m = re.search(r'\b\d{2}/\d{2}/(20\d{2})\b', txt0)
            anio = int(m.group(1)) if m else datetime.now().year
        for page in pdf.pages:
            for ws in _lineas(page):
                texto = ' '.join(w['text'] for w in ws).strip()
                cambio = next((t for et, t in SECCIONES.items()
                               if texto.startswith(et)), None)
                if cambio:
                    seccion = cambio
                    continue
                if seccion is None:
                    continue
                if texto.startswith(('SUB TOTAL', 'Cuotas TEA', 'PERIODO', 'PINTO')):
                    continue
                m = FECHA_RE.match(texto)
                if not m:
                    continue
                dd_c, mmm_c, dd_p, mmm_p, resto = m.groups()
                montos = [(w['text'], w['x1']) for w in ws
                          if MONTO_RE.match(w['text'].replace('US$', ''))]
                if not montos:
                    continue
                if seccion == 'consumo_cuota':
                    cm = CUOTA_RE.search(resto)
                    cuota = f"{cm.group(1)}/{cm.group(2)}" if cm else ''
                    importe_total = float(montos[0][0].replace(',', ''))
                    facturado = float(montos[-1][0].replace(',', ''))
                    moneda = 'Soles' if montos[-1][1] < X_SPLIT else 'Dolares'
                    desc = (resto[:cm.start()] if cm else resto).strip()
                    filas.append(dict(
                        fecha_consumo=_fecha(dd_c, mmm_c, anio),
                        fecha_proceso=_fecha(dd_p, mmm_p, anio),
                        descripcion=desc, tipo=seccion, cuota=cuota,
                        importe_total=importe_total, monto=facturado, moneda=moneda))
                else:
                    valor, x1 = montos[-1]
                    monto = float(valor.replace(',', ''))
                    moneda = 'Soles' if x1 < X_SPLIT else 'Dolares'
                    desc = resto
                    for txt, _ in montos:
                        desc = desc.replace(txt, '')
                    desc = re.sub(r'\s+', ' ', desc).strip()
                    filas.append(dict(
                        fecha_consumo=_fecha(dd_c, mmm_c, anio),
                        fecha_proceso=_fecha(dd_p, mmm_p, anio),
                        descripcion=desc, tipo=seccion, cuota='',
                        importe_total=monto, monto=monto, moneda=moneda))
    return pd.DataFrame(filas)


# ══════════════════════════════════════════
# 2) MOTOR DE CONCILIACIÓN
# ══════════════════════════════════════════

def _cuota_n(c):
    try:
        return int(str(c).split('/')[0])
    except Exception:
        return None


# ══════════════════════════════════════════
# 1b) PARSER — BCP (Tarjeta Visa)
# ══════════════════════════════════════════

X_SPLIT_BCP = 496.0          # separa columna SOLES de DOLARES en BCP
FECHA_TOK = re.compile(r'^(\d{2})([A-Za-z]{3})$')
MONEY_BCP = re.compile(r'^-?[\d,]+\.\d{2}-?$')
CUOTA_PLAN = re.compile(r'^\d{2}/\d{2}$')   # token nº de cuota, p.ej. 03/06
TIPOS_BCP = {'CONSUMO', 'PAGOSERVIC', 'PAGO'}
AUTO_BCP = ['SEGURO DE DESGRAVAMEN', 'COMISION ANUAL POR MEMBRESIA',
            'ENVIO FISICO', 'COMISION POR USO DE CANALES', 'INTERESES']


def _bcp_anios(pdf):
    """Lee el ciclo de facturación (Del / Al) para asignar el año a cada mes."""
    txt = pdf.pages[0].extract_text() or ""
    ds = re.findall(r'(\d{2})/(\d{2})/(\d{2})', txt)
    if len(ds) < 2:
        y = datetime.now().year
        return (1, y), (12, y)
    (_, m1, y1), (_, m2, y2) = ds[0], ds[1]
    return (int(m1), 2000 + int(y1)), (int(m2), 2000 + int(y2))


def _bcp_x_split(page, default=X_SPLIT_BCP):
    """Corte x entre columna SOLES y DÓLARES, leído de los encabezados de la
    página (robusto ante plantillas corridas). Cae al default si no los halla."""
    xs = xd = None
    for w in page.extract_words():
        t = w['text']
        if t == 'Soles' and xs is None:
            xs = w['x1']
        elif t in ('Dólares', 'Dolares') and xd is None:
            xd = w['x0']
    if xs is not None and xd is not None and xd > xs:
        return (xs + xd) / 2.0
    return default


def parse_bcp(pdf_source, anio=None):
    filas = []
    en_cuotas = None  # 'Soles'/'Dolares' mientras se recorre DETALLE PLAN CUOTAS
    with pdfplumber.open(pdf_source) as pdf:
        (sm, sy), (em, ey) = _bcp_anios(pdf)
        x_split = X_SPLIT_BCP
        for page in pdf.pages:
            x_split = _bcp_x_split(page, x_split)   # recalibra por página
            for ws in _lineas(page):
                toks = [w['text'] for w in ws]
                texto = ' '.join(toks)
                up = texto.upper()

                # Sección "DETALLE PLAN CUOTAS SOLES/DOLARES": entrar / salir.
                if 'DETALLE PLAN CUOTAS' in up:
                    en_cuotas = 'Dolares' if ('DOLAR' in up or 'DÓLAR' in up) else 'Soles'
                    continue
                if en_cuotas and (up.startswith(('DESCRIPCION', 'DESCRIPCIÓN',
                                                 'COMPRAS CUOTAS'))
                                  or 'SUB TOTAL' in up or 'MONTO TOTAL' in up):
                    en_cuotas = None

                es_detalle = (len(toks) >= 2 and FECHA_TOK.match(toks[0])
                              and FECHA_TOK.match(toks[1]))

                # Línea del plan de cuotas: 2 fechas + token nº de cuota (03/06).
                # Columnas: fecha_proc fecha_cons DESC importe_total nro/cuota
                #           TEA% capital interés cuota_del_mes
                if en_cuotas and es_detalle and any(CUOTA_PLAN.match(t) for t in toks):
                    cuota_tok = next(t for t in toks if CUOTA_PLAN.match(t))
                    monts = [w for w in ws if MONEY_BCP.match(w['text'])]
                    if monts:
                        mi0 = ws.index(monts[0])
                        importe = float(monts[0]['text'].replace(',', ''))
                        cuota_mes = float(monts[-1]['text'].replace(',', '').replace('-', ''))
                        desc = ' '.join(toks[2:mi0]).strip()
                        mc = FECHA_TOK.match(toks[1])
                        mon = MESES.get(mc.group(2).upper(), 0)
                        y = sy if mon == sm else ey
                        fecha = f"{int(mc.group(1)):02d}/{mon:02d}/{y}" if mon else ''
                        filas.append(dict(
                            fecha_consumo=fecha, fecha_proceso='', descripcion=desc,
                            tipo='consumo_cuota', cuota=cuota_tok,
                            importe_total=importe, monto=cuota_mes, moneda=en_cuotas))
                    continue

                if not es_detalle:
                    # Cargos automáticos del banco (bloque resumen, sin fecha)
                    if 'SUB TOTAL' in texto or 'MONTO TOTAL' in texto:
                        continue
                    for lab in AUTO_BCP:
                        if lab in texto:
                            m = [w for w in ws if MONEY_BCP.match(w['text'])]
                            if m:
                                val = float(m[-1]['text'].replace(',', '').replace('-', ''))
                                filas.append(dict(
                                    fecha_consumo='', fecha_proceso='',
                                    descripcion=lab.title(), tipo='comision', cuota='',
                                    importe_total=val, monto=val,
                                    moneda='Soles' if m[-1]['x1'] < x_split else 'Dolares'))
                    continue
                # Fila de detalle: el tipo va justo antes del monto (último token)
                monts = [w for w in ws if MONEY_BCP.match(w['text'])]
                if not monts:
                    continue
                mw = monts[-1]
                money_idx = ws.index(mw)
                tipo_op = toks[money_idx - 1] if money_idx >= 3 else ''
                if tipo_op not in TIPOS_BCP:
                    continue
                desc = ' '.join(toks[2:money_idx - 1]).strip()
                desc = re.sub(r'\s+(PE|CA|US)$', '', desc).strip()
                mc = FECHA_TOK.match(toks[1])
                mon = MESES.get(mc.group(2).upper(), 0)
                y = sy if mon == sm else ey
                fecha = f"{int(mc.group(1)):02d}/{mon:02d}/{y}"
                val = float(mw['text'].replace(',', '').replace('-', ''))
                filas.append(dict(
                    fecha_consumo=fecha, fecha_proceso='', descripcion=desc,
                    tipo=('pago' if tipo_op == 'PAGO' else 'consumo_revolvente'),
                    cuota='', importe_total=val, monto=val,
                    moneda='Soles' if mw['x1'] < x_split else 'Dolares'))
    return pd.DataFrame(filas)


# Registro de bancos disponibles (parser por banco)
BANCOS = {'Diners': parse_diners, 'BCP': parse_bcp}


def conciliar(df_eecc, df_app, dias_tolerancia=5):
    e = df_eecc.copy()
    a = df_app.copy()
    e['f'] = pd.to_datetime(e['fecha_consumo'], dayfirst=True, errors='coerce')
    a['f'] = pd.to_datetime(a['fecha'], dayfirst=True, errors='coerce')

    e = e[e['tipo'] != 'pago'].copy()  # pagos = transferencias, fuera
    e['cuota_n'] = e['cuota'].map(_cuota_n)
    financiamiento = e[(e.tipo == 'consumo_cuota') & (e.cuota_n > 1)].copy()
    e = e[~((e.tipo == 'consumo_cuota') & (e.cuota_n > 1))].copy()
    e['monto_match'] = e.apply(
        lambda r: r['importe_total'] if r['tipo'] == 'consumo_cuota' else r['monto'],
        axis=1)

    # ── Pasada 1: cruce directo 1 a 1 (monto exacto + cuenta + fecha) ──
    # Las transferencias NO se cruzan directo: en una tarjeta no hay líneas de
    # "transferencia" (eso son pagos/abonos). Una transferencia de salida es la
    # parte reembolsada de un consumo partido, así que se reserva para la Pasada 2.
    # Si no se reservara, un consumo del EECC con el mismo monto que una
    # transferencia (p.ej. S/ 20) se la "robaría" y el consumo partido no cuadraría.
    es_tr = a['es_transfer'].astype(bool) if 'es_transfer' in a.columns \
        else pd.Series(False, index=a.index)
    usados, conciliados, pendientes = set(), [], []
    for _, r in e.iterrows():
        mask = ((~a.index.isin(usados)) &
                (a['cuenta_app'] == r['cuenta_app']) &
                ((a['monto'] - r['monto_match']).abs() < 0.01))
        # Un CONSUMO no puede emparejar una transferencia (es la parte reembolsada
        # de un consumo partido, reservada para la Pasada 2). Pero una COMISIÓN
        # —p.ej. Seguro de Desgravamen— sí: a veces se registra como transferencia.
        if r['tipo'] != 'comision':
            mask = mask & (~es_tr)
        cand = a[mask]
        if not cand.empty:
            # Preferir SIEMPRE un registro que NO sea transferencia: así una
            # comisión (seguro) toma su registro real y no se come la transferencia
            # de reembolso que un consumo partido necesita en la Pasada 2.
            cand = cand.assign(_et=es_tr.loc[cand.index].astype(int))
            if pd.isna(r['f']):
                # El EECC no trae fecha (p.ej. Seguro de Desgravamen): cruzar por
                # monto + cuenta, sin exigir fecha. No-transfer primero, luego la más antigua.
                cand = cand.sort_values(['_et', 'f'])
            else:
                cand = cand.assign(dd=(cand['f'] - r['f']).abs())
                cand = cand[cand['dd'].dt.days <= dias_tolerancia].sort_values(['_et', 'dd'])
        if cand is not None and not cand.empty:
            m = cand.iloc[0]
            usados.add(m.name)
            conciliados.append(dict(
                fecha=r['fecha_consumo'], comercio=r['descripcion'],
                monto=r['monto_match'], cuenta_app=r['cuenta_app'],
                registro_app=m['beneficiario'], fecha_app=m['fecha'],
                match='directo', partes=None, moneda=r.get('moneda', 'Soles')))
        else:
            pendientes.append(r)

    # ── Pasada 2: consumo dividido en el app ──
    # Combinación de 2-3 registros cuya suma == línea del EECC. Las partes de
    # CONSUMO deben estar cerca de la fecha del EECC; una TRANSFERENCIA (reembolso)
    # puede registrarse mucho después (cuando te devuelven el dinero), así que se
    # busca en una ventana más amplia (VENTANA_TRANSFER_DIAS). Se exige: mismo
    # beneficiario o que haya una transferencia, y al menos una parte que NO sea
    # transferencia (un consumo real). Ya no se agrupa por día exacto.
    VENTANA_TRANSFER_DIAS = 60
    falta = []
    for r in pendientes:
        libres = a[(~a.index.isin(usados)) & (a['cuenta_app'] == r['cuenta_app'])].copy()
        hallado = None
        if not libres.empty:
            es_t = (libres['es_transfer'].astype(bool) if 'es_transfer' in libres.columns
                    else pd.Series(False, index=libres.index))
            dd = (libres['f'] - r['f']).abs().dt.days
            cerca = libres[(~es_t) & (dd <= dias_tolerancia)]          # consumos cercanos
            transf = libres[es_t & (dd <= VENTANA_TRANSFER_DIAS)]      # transferencias (ventana amplia)
            pool = pd.concat([cerca, transf])
            if not pool.empty:
                pool = pool.assign(_dd=(pool['f'] - r['f']).abs().dt.days).sort_values('_dd')
                if len(pool) > 18:
                    pool = pool.iloc[:18]
                idxs = list(pool.index)
                for k in (2, 3):
                    for combo in combinations(idxs, k):
                        sub = a.loc[list(combo)]
                        if abs(sub['monto'].sum() - r['monto_match']) >= 0.01:
                            continue
                        tiene_transfer = bool(sub['es_transfer'].any()) \
                            if 'es_transfer' in sub.columns else False
                        todas_transfer = bool(sub['es_transfer'].all()) \
                            if 'es_transfer' in sub.columns else False
                        mismo_benef = sub['beneficiario'].nunique() == 1
                        if todas_transfer:          # un split necesita un consumo real
                            continue
                        if mismo_benef or tiene_transfer:
                            hallado = list(combo)
                            break
                    if hallado:
                        break
        if hallado:
            combo = hallado
            usados.update(combo)
            partes = [dict(
                fecha=a.loc[i, 'fecha'],
                beneficiario=a.loc[i, 'beneficiario'],
                categoria=(a.loc[i, 'categoria'] if 'categoria' in a.columns else ''),
                monto=float(a.loc[i, 'monto']),
                es_transfer=bool(a.loc[i, 'es_transfer']) if 'es_transfer' in a.columns else False)
                for i in combo]
            # nombre y fecha representativos: los del consumo real, no la transferencia
            no_tr = [p for p in partes if not p['es_transfer']]
            ben = no_tr[0]['beneficiario'] if no_tr else partes[0]['beneficiario']
            fecha_rep = no_tr[0]['fecha'] if no_tr else partes[0]['fecha']
            conciliados.append(dict(
                fecha=r['fecha_consumo'], comercio=r['descripcion'],
                monto=r['monto_match'], cuenta_app=r['cuenta_app'],
                registro_app=ben, fecha_app=str(fecha_rep),
                match='dividido', partes=partes, moneda=r.get('moneda', 'Soles')))
        else:
            falta.append(dict(
                fecha=r['fecha_consumo'], descripcion=r['descripcion'],
                monto=r['monto_match'], cuenta_app=r['cuenta_app'],
                tipo=r['tipo'], moneda=r.get('moneda', 'Soles')))

    en_app = a[~a.index.isin(usados)][
        ['fecha', 'beneficiario', 'monto', 'cuenta_app']].copy()

    return {
        'conciliados': pd.DataFrame(conciliados),
        'falta_en_app': pd.DataFrame(falta),
        'en_app_no_eecc': en_app,
        'financiamiento': financiamiento[
            ['fecha_consumo', 'descripcion', 'cuota', 'monto', 'moneda']],
    }


# ══════════════════════════════════════════
# 3) ESCRITURA A HOJA PENDIENTES (no toca Movimientos)
# ══════════════════════════════════════════

HOJA_PENDIENTES = "🔄 Pendientes Conciliación"


def _enviar_pendientes(faltantes, conectar_sheets, sheet_id):
    gc = conectar_sheets()
    sh = gc.open_by_key(sheet_id)
    try:
        ws = sh.worksheet(HOJA_PENDIENTES)
    except Exception:
        ws = sh.add_worksheet(title=HOJA_PENDIENTES, rows=200, cols=8)
        ws.append_row(["Fecha", "Descripción", "Monto", "Cuenta",
                       "Tipo EECC", "Origen", "Estado", "Cargado a Movimientos"])
    filas = [[r.fecha, r.descripcion, float(r.monto), r.cuenta_app,
              r.tipo, "Diners", "Por registrar", ""]
             for r in faltantes.itertuples()]
    if filas:
        ws.append_rows(filas, value_input_option="USER_ENTERED")
    return len(filas)


# ══════════════════════════════════════════
# 4) VISTA
# ══════════════════════════════════════════

def _kpi(label, valor, clase=""):
    return (f'<div class="kpi"><div class="kpi-label">{label}</div>'
            f'<div class="kpi-val {clase}">{valor}</div></div>')


def _col(df, cands):
    low = {str(c).strip().lower(): c for c in df.columns}
    for c in cands:
        if c in df.columns:
            return c
        if c.lower() in low:
            return low[c.lower()]
    return None


def _es_activa(v):
    return str(v).strip().lower() in (
        "sí", "si", "true", "1", "x", "yes", "verdadero", "activo", "activa", "vigente")


def _cuentas_por_moneda(cuentas, solo_activas):
    """Opciones (soles, dolares) ordenadas por 'Orden', activas primero.
    Una cuenta marcada dólar solo va al filtro de dólares; una de soles solo a soles;
    si la moneda no es clara, aparece en ambos filtros."""
    col_nom = _col(cuentas, ["Nombre Cuenta", "Nombre"])
    col_mon = _col(cuentas, ["Moneda"])
    col_ord = _col(cuentas, ["Orden"])
    col_act = _col(cuentas, ["Activa", "Activo"])

    c = cuentas.copy()
    c["_nom"] = c[col_nom].astype(str).str.strip()
    c = c[c["_nom"] != ""]
    c["_ord"] = pd.to_numeric(c[col_ord], errors="coerce").fillna(9999) if col_ord else 9999
    c["_act"] = c[col_act].map(_es_activa) if col_act else True

    def _cur(row):
        blob = ((str(row[col_mon]) if col_mon else "") + " " + row["_nom"]).lower()
        if any(k in blob for k in ("dolar", "dólar", "usd", "us$")):
            return "D"
        if any(k in blob for k in ("sol", "pen", "s/")):
            return "S"
        return "?"
    c["_cur"] = c.apply(_cur, axis=1)

    if solo_activas:
        c = c[c["_act"]]
    c = c.sort_values(["_act", "_ord", "_nom"], ascending=[False, True, True])

    todas = c["_nom"].tolist()
    soles = c[c["_cur"].isin(["S", "?"])]["_nom"].tolist() or todas
    dolar = c[c["_cur"].isin(["D", "?"])]["_nom"].tolist() or todas
    return soles, dolar


def _fmt(n):
    try:
        return f"{float(n):,.2f}"
    except Exception:
        return str(n)


def _tabla_conciliados(conc):
    """Tabla única de conciliados; las filas divididas (2-3 registros del app)
    se muestran con un desplegable que abre el detalle de sus partes."""
    esc = _html.escape
    cols = "0.85fr 2fr 0.8fr 1.3fr 1.9fr 1.05fr"
    css = f"""<style>
.ctab{{font-size:13px;border:1px solid #e5e7eb;border-radius:10px;overflow:hidden;margin-top:4px}}
.ctab .hd,.ctab .rw,.ctab summary{{display:grid;grid-template-columns:{cols};
  gap:8px;padding:8px 12px;align-items:center}}
.ctab .hd{{background:#f3f4f6;font-weight:600;color:#374151}}
.ctab .rw,.ctab details{{border-top:1px solid #eee}}
.ctab summary{{cursor:pointer;list-style:none}}
.ctab summary::-webkit-details-marker{{display:none}}
.ctab summary:hover{{background:#f9fafb}}
.ctab .mono{{text-align:right;font-variant-numeric:tabular-nums}}
.ctab .det{{background:#fafafa;padding:2px 12px 10px 34px}}
.ctab .drow{{display:grid;grid-template-columns:0.9fr 2fr 1.6fr 0.9fr;gap:8px;
  padding:5px 0;border-top:1px dashed #e5e7eb;color:#4b5563;font-size:12px}}
.ctab .dh{{font-weight:600;color:#6b7280}}
.ctab .ct{{display:inline-block;transition:transform .12s;color:#6366f1;font-size:11px}}
.ctab details[open] .ct{{transform:rotate(90deg)}}
.bdg{{border-radius:6px;padding:1px 8px;font-size:11px;font-weight:600;white-space:nowrap}}
.bdg-x{{background:#e8f7f0;color:#0f7a52}}
.bdg-d{{background:#eef2ff;color:#3730a3}}
.tw{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
</style>"""
    h = [css, '<div class="ctab">',
         '<div class="hd"><div>Fecha EECC</div><div>Comercio</div>'
         '<div class="mono">Monto</div><div>Cuenta</div>'
         '<div>Registro en app</div><div>Cruce</div></div>']
    for _, row in conc.iterrows():
        partes = row.get('partes')
        _sim = "US$" if str(row.get('moneda', 'Soles')) == 'Dolares' else "S/"
        f, com = esc(str(row['fecha'])), esc(str(row['comercio']))
        mo, cta = f"{_sim} {_fmt(row['monto'])}", esc(str(row['cuenta_app']))
        reg = esc(str(row['registro_app']))
        if isinstance(partes, list) and len(partes) >= 2:
            bdg = f'<span class="bdg bdg-d">dividido ({len(partes)})</span>'
            det = ['<div class="det">',
                   '<div class="drow dh"><div>Fecha</div><div>Beneficiario</div>'
                   '<div>Categoría</div><div class="mono">Monto</div></div>']
            for p in partes:
                es_tr = bool(p.get("es_transfer"))
                ben_p = ("↩ " if es_tr else "") + str(p["beneficiario"])
                cat_p = str(p.get("categoria", "") or ("Transferencia (reembolso)" if es_tr else ""))
                det.append(
                    f'<div class="drow"><div>{esc(str(p["fecha"]))}</div>'
                    f'<div class="tw">{esc(ben_p)}</div>'
                    f'<div class="tw">{esc(cat_p)}</div>'
                    f'<div class="mono">{_sim} {_fmt(p["monto"])}</div></div>')
            det.append('</div>')
            h.append(
                f'<details><summary><div>{f}</div><div class="tw">{com}</div>'
                f'<div class="mono">{mo}</div><div class="tw">{cta}</div>'
                f'<div class="tw"><span class="ct">▸</span> {reg}</div>'
                f'<div>{bdg}</div></summary>' + ''.join(det) + '</details>')
        else:
            h.append(
                f'<div class="rw"><div>{f}</div><div class="tw">{com}</div>'
                f'<div class="mono">{mo}</div><div class="tw">{cta}</div>'
                f'<div class="tw">{reg}</div>'
                f'<div><span class="bdg bdg-x">directo</span></div></div>')
    h.append('</div>')
    return ''.join(h)


def _eecc_a_excel(eecc):
    """Exporta a Excel todos los gastos del estado de cuenta (consumos,
    cuotas y comisiones), más una hoja aparte con el detalle de cuotas para
    poder cuadrar la deuda total. Devuelve los bytes del .xlsx."""
    import io
    TIPO_ES = {
        'consumo_revolvente': 'Consumo',
        'consumo_cuota': 'Consumo en cuotas',
        'comision': 'Comisión / cargo',
        'pago': 'Pago / abono',
    }
    e = eecc.copy()
    e['Tipo'] = e['tipo'].map(TIPO_ES).fillna(e['tipo'])
    base = e.rename(columns={
        'fecha_consumo': 'Fecha consumo', 'fecha_proceso': 'Fecha proceso',
        'descripcion': 'Descripción', 'moneda': 'Moneda', 'cuota': 'Cuota',
        'importe_total': 'Importe total (compra)', 'monto': 'Monto facturado (mes)',
    })
    cols = ['Fecha consumo', 'Fecha proceso', 'Descripción', 'Tipo', 'Moneda',
            'Cuota', 'Importe total (compra)', 'Monto facturado (mes)']
    base = base[[c for c in cols if c in base.columns]]

    gastos = base[base['Tipo'] != 'Pago / abono'].copy()
    cuotas = base[base['Tipo'] == 'Consumo en cuotas'].copy()

    # En las cuotas: nº restantes y saldo pendiente aprox (cuota × restantes).
    # Exacto cuando la TEA es 0%; aproximado si hay interés.
    if not cuotas.empty:
        def _restantes(c):
            try:
                n, tot = str(c).split('/')
                return max(int(tot) - int(n), 0)
            except Exception:
                return None
        cuotas['Cuotas restantes'] = cuotas['Cuota'].map(_restantes)
        cuotas['Saldo pendiente aprox'] = (
            cuotas['Monto facturado (mes)'] * cuotas['Cuotas restantes'])

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine='openpyxl') as xw:
        gastos.to_excel(xw, sheet_name='Gastos EECC', index=False)
        if not cuotas.empty:
            cuotas.to_excel(xw, sheet_name='Cuotas', index=False)
    buf.seek(0)
    return buf.getvalue()


def render(mov, cuentas, conectar_sheets, sheet_id):
    st.markdown('<div class="titulo">Conciliación</div>', unsafe_allow_html=True)
    st.caption("Sube el estado de cuenta de tu tarjeta y crúzalo con lo registrado.")
    st.markdown("""<style>
.st-key-btn_conciliar button{background:#1baf7a !important;color:#fff !important;
  border:none !important;font-weight:700;width:100%;}
.st-key-btn_conciliar button:hover{background:#148f63 !important;color:#fff !important;}
</style>""", unsafe_allow_html=True)

    banco = st.radio("Banco", list(BANCOS.keys()), horizontal=True)
    archivo = st.file_uploader("Estado de cuenta (PDF)", type=["pdf"])
    if not archivo:
        st.info(f"Sube un PDF de {banco} para empezar.")
        return

    if banco == "Diners":
        col_a, col_b = st.columns([1, 1])
        with col_a:
            anio = st.number_input(
                "Año del periodo", min_value=2020, max_value=2100,
                value=datetime.now().year, step=1,
                help="Diners no trae el año en las fechas; se usa este.")
        with col_b:
            dias = st.slider("Tolerancia de fechas (días)", 0, 15, 5)
    else:
        # BCP detecta el año solo del ciclo de facturación: no se pide.
        anio = datetime.now().year
        dias = st.slider("Tolerancia de fechas (días)", 0, 15, 5)

    try:
        eecc = BANCOS[banco](archivo, anio=int(anio))
    except Exception as e:
        st.error(f"No se pudo leer el PDF: {e}")
        return
    if eecc.empty:
        st.warning("No se detectaron movimientos en el PDF.")
        return

    # Resumen del EECC
    n_cons = (eecc.tipo.isin(['consumo_revolvente', 'consumo_cuota'])).sum()
    n_com = (eecc.tipo == 'comision').sum()
    n_pago = (eecc.tipo == 'pago').sum()
    c1, c2, c3 = st.columns(3)
    c1.markdown(_kpi("Consumos", n_cons), unsafe_allow_html=True)
    c2.markdown(_kpi("Comisiones", n_com), unsafe_allow_html=True)
    c3.markdown(_kpi("Pagos (excluidos)", n_pago, "gris"), unsafe_allow_html=True)

    # Descargar a Excel todos los gastos del estado de cuenta (para cuadrar la
    # deuda total, incluidas las cuotas), sin depender del cruce.
    try:
        st.download_button(
            "📥 Descargar gastos del estado de cuenta (Excel)",
            _eecc_a_excel(eecc),
            file_name=f"gastos_eecc_{banco.lower()}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="dl_eecc_xlsx",
        )
    except Exception as e:
        st.caption(f"⚠️ No se pudo preparar el Excel: {e}")

    # Mapeo columna del EECC -> cuenta del app
    st.markdown('<div class="sub">¿A qué cuenta va cada columna?</div>',
                unsafe_allow_html=True)
    solo_act = st.toggle("Solo cuentas activas", value=True, key="conc_solo_act")
    op_soles, op_dolar = _cuentas_por_moneda(cuentas, solo_act)
    if not op_soles and not op_dolar:
        st.warning("No hay cuentas disponibles con ese filtro.")
        return

    def _idx(opciones):
        for i, o in enumerate(opciones):
            if banco.lower() in o.lower():
                return i
        return 0

    m1, m2 = st.columns(2)
    with m1:
        cta_soles = st.selectbox("Consumos en SOLES", op_soles, index=_idx(op_soles))
    with m2:
        cta_dolar = st.selectbox("Consumos en DÓLARES", op_dolar, index=_idx(op_dolar))

    if st.button("🔍 Conciliar", type="primary", key="btn_conciliar"):
        # EECC -> asignar cuenta segun moneda
        eecc = eecc.copy()
        eecc['cuenta_app'] = eecc['moneda'].map(
            {'Soles': cta_soles, 'Dolares': cta_dolar})

        # Movimientos del app en esas 2 cuentas dentro del periodo.
        # Incluimos SALIDAS de la tarjeta (Monto Neto < 0): consumos (Egreso) y
        # transferencias de salida como "Transferir a Sueldo BCP" (parte reembolsada
        # de un consumo). Se excluyen los pagos a la tarjeta (Monto Neto > 0).
        # La ventana se calcula SOLO con consumos del ciclo: las cuotas traen la
        # fecha de compra original (meses atrás) y ensancharían el rango de más.
        _ciclo = eecc[eecc['tipo'] != 'consumo_cuota']
        fechas = pd.to_datetime(_ciclo['fecha_consumo'], dayfirst=True,
                                errors='coerce').dropna()
        if fechas.empty:
            fechas = pd.to_datetime(eecc['fecha_consumo'], dayfirst=True,
                                    errors='coerce').dropna()
        fmin, fmax = fechas.min().date(), fechas.max().date()
        td = timedelta(days=int(dias))

        neto = pd.to_numeric(mov["Monto Neto"], errors='coerce') if "Monto Neto" in mov.columns \
            else -pd.to_numeric(mov["Monto"], errors='coerce')
        a = mov[(mov["Cuenta Nombre"].isin([cta_soles, cta_dolar])) &
                (neto < 0) &
                (mov["Fecha"].dt.date >= fmin - td) &
                (mov["Fecha"].dt.date <= fmax + td)].copy()
        df_app = pd.DataFrame({
            'fecha': a["Fecha"].dt.strftime("%d/%m/%Y"),
            'monto': pd.to_numeric(a["Monto"], errors='coerce').fillna(0),
            'cuenta_app': a["Cuenta Nombre"],
            'beneficiario': a["Desc"] if "Desc" in a.columns else a["Cuenta Nombre"],
            'categoria': (a["Cat Nombre"] if "Cat Nombre" in a.columns
                          else (a["Sub Nombre"] if "Sub Nombre" in a.columns else "")),
            'es_transfer': (a["Tipo"].astype(str).str.strip() == "Transferencia")
                           if "Tipo" in a.columns else False,
        }).reset_index(drop=True)

        st.session_state['conc_res'] = conciliar(eecc, df_app, dias_tolerancia=int(dias))

    if 'conc_res' not in st.session_state:
        st.stop()

    r = st.session_state['conc_res']
    conc, falta = r['conciliados'], r['falta_en_app']
    en_app, fin = r['en_app_no_eecc'], r['financiamiento']

    st.markdown('<div class="sub">Resultado</div>', unsafe_allow_html=True)
    k1, k2, k3 = st.columns(3)
    k1.markdown(_kpi("Cuadran", len(conc), "pos"), unsafe_allow_html=True)
    k2.markdown(_kpi("Faltan en tu app", len(falta), "neg" if len(falta) else "pos"),
                unsafe_allow_html=True)
    k3.markdown(_kpi("Solo en tu app", len(en_app), "gris"), unsafe_allow_html=True)

    # ── Cuadre de saldo total: EECC vs sistema, por moneda ──
    # EECC (lo que el banco dice que gastaste) = conciliados + faltantes.
    # Sistema (lo que tienes registrado)        = conciliados + solo-en-app.
    # La diferencia se explica SIEMPRE por faltantes y/o excesos.
    def _tot_moneda(df, m):
        if df is None or df.empty:
            return 0.0
        d = df.copy()
        if 'moneda' not in d.columns:   # en_app no trae moneda: inferir por cuenta
            d['moneda'] = d['cuenta_app'].map(
                lambda c: 'Dolares' if c == cta_dolar else 'Soles')
        s = pd.to_numeric(d[d['moneda'] == m]['monto'], errors='coerce').fillna(0)
        return float(s.sum())

    st.markdown('<div class="sub">⚖️ Cuadre de saldo total</div>', unsafe_allow_html=True)
    hay_cuadre = False
    for m, sim in (('Soles', 'S/'), ('Dolares', 'US$')):
        eecc_tot = _tot_moneda(conc, m) + _tot_moneda(falta, m)
        sis_tot = _tot_moneda(conc, m) + _tot_moneda(en_app, m)
        if abs(eecc_tot) < 0.01 and abs(sis_tot) < 0.01:
            continue
        hay_cuadre = True
        dif = round(sis_tot - eecc_tot, 2)
        cA, cB, cC = st.columns(3)
        cA.markdown(_kpi(f"Estado de cuenta ({sim})", f"{sim} {_fmt(eecc_tot)}"),
                    unsafe_allow_html=True)
        cB.markdown(_kpi(f"Tu sistema ({sim})", f"{sim} {_fmt(sis_tot)}"),
                    unsafe_allow_html=True)
        clase = "pos" if abs(dif) < 0.01 else "neg"
        cC.markdown(_kpi("Diferencia", f"{sim} {_fmt(dif)}", clase),
                    unsafe_allow_html=True)
        if abs(dif) < 0.01:
            st.caption(f"✅ {sim}: cuadra con el estado de cuenta.")
        elif dif < 0:
            st.caption(f"🔴 {sim}: te falta ingresar {sim} {_fmt(-dif)} al sistema "
                       f"(ver «falta en tu app» abajo).")
        else:
            st.caption(f"🟡 {sim}: tu sistema tiene {sim} {_fmt(dif)} de más que el "
                       f"estado de cuenta (ver «solo en tu app»: posible duplicado, "
                       f"monto distinto o cuenta equivocada).")
    if not hay_cuadre:
        st.caption("Sin montos para cuadrar en el periodo.")

    # ── Posible "mismo movimiento, monto distinto" (solo para corregir) ──
    # Empareja un faltante del EECC con un sobrante del sistema cuando coinciden
    # cuenta y fecha (± tolerancia) y el monto difiere poco (≤ max(S/1.00, 5%)).
    # NO los da por cuadrados: para cerrar, los montos deben quedar EXACTOS.
    # Los saca de las listas de faltan/sobran para no contarlos doble; el cuadre
    # de saldo de arriba ya se calculó con los totales completos.
    TOL_ABS, TOL_PCT = 1.00, 0.05
    posibles, fa_drop, ea_drop = [], [], []
    if not falta.empty and not en_app.empty:
        ea = en_app.copy()
        ea['_mon'] = ea['cuenta_app'].map(
            lambda c: 'Dolares' if c == cta_dolar else 'Soles')
        ea['_f'] = pd.to_datetime(ea['fecha'], dayfirst=True, errors='coerce')
        fa_f = pd.to_datetime(falta['fecha'], dayfirst=True, errors='coerce')
        usados = set()
        for fi, fr in falta.iterrows():
            f_monto = float(pd.to_numeric(fr['monto'], errors='coerce') or 0)
            cand = ea[(~ea.index.isin(usados)) & (ea['cuenta_app'] == fr['cuenta_app'])]
            mejor = None
            for ei, er in cand.iterrows():
                e_monto = float(pd.to_numeric(er['monto'], errors='coerce') or 0)
                dif = abs(e_monto - f_monto)
                if dif <= 0:
                    continue
                if pd.notna(fa_f[fi]) and pd.notna(er['_f']) \
                        and abs((er['_f'] - fa_f[fi]).days) > int(dias):
                    continue
                tol = max(TOL_ABS, TOL_PCT * max(abs(e_monto), abs(f_monto)))
                if dif <= tol and (mejor is None or dif < mejor[1]):
                    mejor = (ei, dif, e_monto, str(er.get('beneficiario', '')))
            if mejor:
                usados.add(mejor[0])
                fa_drop.append(fi)
                ea_drop.append(mejor[0])
                posibles.append(dict(
                    Fecha=fr['fecha'], Cuenta=fr['cuenta_app'],
                    **{'Comercio (EECC)': fr['descripcion'],
                       'Monto EECC': f_monto,
                       'Registro (sistema)': mejor[3],
                       'Monto sistema': mejor[2],
                       'Diferencia': round(mejor[2] - f_monto, 2)}))

    if posibles:
        falta = falta.drop(index=fa_drop)
        en_app = en_app.drop(index=ea_drop)
        st.markdown('<div class="sub">🟠 Posible monto distinto (corregir para que cierre)</div>',
                    unsafe_allow_html=True)
        st.dataframe(pd.DataFrame(posibles), use_container_width=True, hide_index=True)
        st.caption("Mismo día y cuenta, monto parecido: casi seguro es la misma "
                   "transacción con el monto mal tecleado. Corrige el monto en el "
                   "sistema para que quede EXACTO — no cuentan como cuadradas.")

    # Falta en app -> lo importante
    st.markdown('<div class="sub">🔴 En el estado de cuenta, falta en tu app</div>',
                unsafe_allow_html=True)
    if falta.empty:
        st.success("Todo lo del estado de cuenta ya está registrado. 🎉")
    else:
        vista_falta = falta.rename(columns={
            'fecha': 'Fecha', 'descripcion': 'Comercio', 'monto': 'Monto',
            'cuenta_app': 'Cuenta', 'tipo': 'Tipo', 'moneda': 'Moneda'})
        st.dataframe(vista_falta, use_container_width=True, hide_index=True)
        if 'moneda' in falta.columns:
            t_sol = falta[falta['moneda'] != 'Dolares']['monto'].sum()
            t_dol = falta[falta['moneda'] == 'Dolares']['monto'].sum()
            partes_tot = []
            if t_sol:
                partes_tot.append(f"S/ {t_sol:,.2f}")
            if t_dol:
                partes_tot.append(f"US$ {t_dol:,.2f}")
            tot_txt = " · ".join(partes_tot) if partes_tot else "S/ 0.00"
        else:
            tot_txt = f"S/ {falta['monto'].sum():,.2f}"
        st.caption(f"{len(falta)} movimientos · {tot_txt} sin registrar")

        b1, b2 = st.columns(2)
        with b1:
            st.download_button(
                "⬇️ Descargar faltantes (CSV)",
                vista_falta.to_csv(index=False).encode('utf-8'),
                file_name="faltantes_conciliacion.csv", mime="text/csv")
        with b2:
            if st.button(f"📤 Enviar a «{HOJA_PENDIENTES}»"):
                try:
                    n = _enviar_pendientes(falta, conectar_sheets, sheet_id)
                    st.success(f"{n} movimientos enviados. Cárgalos desde AppSheet "
                               "para que se generen sus IDs y el Deducible.")
                except Exception as e:
                    st.error(f"No se pudo escribir en la hoja: {e}")

    # En app, no en EECC
    if not en_app.empty:
        with st.expander(f"🟡 En tu app pero no en el estado de cuenta ({len(en_app)})"):
            st.caption("Revisar: pagado con otro medio, duplicado, o cuenta equivocada.")
            st.dataframe(en_app.rename(columns={
                'fecha': 'Fecha', 'beneficiario': 'Descripción',
                'monto': 'Monto', 'cuenta_app': 'Cuenta'}),
                use_container_width=True, hide_index=True)

    # Financiamiento de cuotas
    if not fin.empty:
        with st.expander(f"ℹ️ Cuotas de compras ya registradas ({len(fin)})"):
            st.caption("Son cuotas siguientes de compras que ya registraste completas. "
                       "No hay que hacer nada.")
            st.dataframe(fin.rename(columns={
                'fecha_consumo': 'Fecha', 'descripcion': 'Comercio',
                'cuota': 'Cuota', 'monto': 'Monto', 'moneda': 'Moneda'}),
                use_container_width=True, hide_index=True)

    # Conciliados
    if not conc.empty:
        n_div = int((conc['match'] == 'dividido').sum()) if 'match' in conc else 0
        etiqueta = f"✅ Conciliados ({len(conc)})"
        if n_div:
            etiqueta += f" · {n_div} de compras divididas"
        with st.expander(etiqueta):
            st.markdown(_tabla_conciliados(conc), unsafe_allow_html=True)
