r"""VRML 2.0 (imos-eksport) -> binaer glTF (.glb).

Flater hierarkiet, grupperer trekanter per materiale, bygger inn teksturer.
Bruk:  python wrl2glb.py <inn.wrl> <ut.glb> [PXM_..._CADOUTPUT.xml]
(PXM-fila finnes automatisk i <wrl-mappe>\PXM hvis den ikke oppgis; gir kantlist per kant.)
"""
import sys, os, json, struct, io, math, re
import numpy as np
from PIL import Image

TEX_ROOT_MAP = [(r"\\fidc02\imos AG", "I:"), (r"\fidc02\imos AG", "I:")]
TEX_TINT = {'ix_oak_m.jpg': [0.42, 0.30, 0.22], 'i_wood_oak_gloss.jpg': [0.42, 0.30, 0.22]}  # moerk beis paa eik
TEX_OVERRIDE = {'fag_fenixj5003_oro_cortez.jpg': r'I:\Library\IVIS\IX_ALUMINIUM_BRUSHED.JPG'}
MAX_TEX = 2048


# ---------------------------------------------------------------- tokenizer
def tokenize(text):
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
        elif c in " \t\r\n,":
            i += 1
        elif c in "{}[]":
            out.append(c)
            i += 1
        elif c == '"':
            j = i + 1
            buf = []
            while j < n and text[j] != '"':
                # imos skriver raa Windows-stier, saa bare \" og \\ er escape
                if text[j] == "\\" and j + 1 < n and text[j + 1] in '"\\':
                    buf.append(text[j + 1])
                    j += 2
                else:
                    buf.append(text[j])
                    j += 1
            out.append('"' + "".join(buf))
            i = j + 1
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n,{}[]"#':
                j += 1
            out.append(text[i:j])
            i = j
    return out


class P:
    def __init__(self, toks):
        self.t, self.i = toks, 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def next(self):
        v = self.t[self.i]
        self.i += 1
        return v


def is_num(s):
    try:
        float(s)
        return True
    except (TypeError, ValueError):
        return False


def parse_node(p, defs):
    """Leser [DEF navn] Type { ... } eller USE navn. Returnerer dict."""
    tok = p.next()
    name = None
    if tok == "DEF":
        name = p.next()
        tok = p.next()
    if tok == "USE":
        return defs.get(p.next())
    ntype = tok
    node = {"_type": ntype}
    if p.peek() == "{":
        p.next()
        while p.peek() is not None and p.peek() != "}":
            node.update(parse_field(p, defs))
        if p.peek() == "}":
            p.next()
    if name:
        node["_name"] = name
        defs[name] = node
    return node


def parse_field(p, defs):
    key = p.next()
    v = p.peek()
    if v == "[":
        p.next()
        items, nums = [], []
        while p.peek() is not None and p.peek() != "]":
            if is_num(p.peek()):
                nums.append(float(p.next()))
            elif p.peek() == "[":        # nested, hopp over
                depth = 0
                while p.peek() is not None:
                    t = p.next()
                    if t == "[":
                        depth += 1
                    elif t == "]":
                        depth -= 1
                        if depth == 0:
                            break
            else:
                items.append(parse_node(p, defs))
        if p.peek() == "]":
            p.next()
        return {key: nums if nums else items}
    if is_num(v):
        nums = []
        while p.peek() is not None and is_num(p.peek()):
            nums.append(float(p.next()))
        return {key: nums[0] if len(nums) == 1 else nums}
    if v in ("TRUE", "FALSE"):
        p.next()
        return {key: v == "TRUE"}
    if v is not None and v.startswith('"'):
        return {key: p.next()[1:]}
    return {key: parse_node(p, defs)}


# ---------------------------------------------------------------- matriser
def mat_translate(t):
    m = np.eye(4)
    m[:3, 3] = t
    return m


def mat_scale(s):
    m = np.eye(4)
    m[0, 0], m[1, 1], m[2, 2] = s
    return m


def mat_rotate(r):
    x, y, z, a = r
    ln = math.sqrt(x * x + y * y + z * z)
    if ln < 1e-12 or abs(a) < 1e-12:
        return np.eye(4)
    x, y, z = x / ln, y / ln, z / ln
    c, s, t = math.cos(a), math.sin(a), 1 - math.cos(a)
    m = np.eye(4)
    m[:3, :3] = [
        [t * x * x + c,     t * x * y - s * z, t * x * z + s * y],
        [t * x * y + s * z, t * y * y + c,     t * y * z - s * x],
        [t * x * z - s * y, t * y * z + s * x, t * z * z + c],
    ]
    return m


def transform_matrix(node):
    tr = node.get("translation", [0, 0, 0])
    rot = node.get("rotation", [0, 0, 1, 0])
    sc = node.get("scale", [1, 1, 1])
    ctr = node.get("center", [0, 0, 0])
    so = node.get("scaleOrientation", [0, 0, 1, 0])
    tr = tr if isinstance(tr, list) else [tr, 0, 0]
    sc = sc if isinstance(sc, list) else [sc, sc, sc]
    ctr = ctr if isinstance(ctr, list) else [ctr, 0, 0]
    m = mat_translate(tr) @ mat_translate(ctr) @ mat_rotate(rot) @ mat_rotate(so)
    m = m @ mat_scale(sc) @ mat_rotate([so[0], so[1], so[2], -so[3]])
    return m @ mat_translate([-c for c in ctr])


# ---------------------------------------------------------------- traversering
class Bucket:
    def __init__(self):
        self.pos, self.uv, self.idx = [], [], []


# Kantlist per kant hentes fra imos sin PXM-fil (PXM\PXM_<ordre>_01_CADOUTPUT.xml).
# VRML-en har hver kant som egen node «EdgeK» paa delens koordinater «BT<del-id>CO»,
# og K er samme nummer som kantens cid i PXM. Fargen i VRML kan ikke brukes:
# imos gir kanter uten kantlist samme dekor som flaten.
KANTDATA = {}          # {del-id: {cid: "ABS_1,0_F7927"}}
HOPP_OVER = set()      # del-ID-er der VRML og PXM ikke har like mange kanter

# imos sin VR Link trianguler gjennomgaaende utfresinger feil: den legger en
# diagonal trekant tvers over aapningen (paa begge flater, pluss en skraa
# sideflate). Konturen i VRML-en er riktig, men flatene daekker halve hullet,
# saa plata ser uopskaaret ut i 3D. Rektanglene fra PXM («pocket rect» med
# through=yes) brukes til aa kaste de falske flatene. Verifisert 19.11.2026 paa
# 2026 087 Test eilighet del 1, bunnplate NC 10303: lomme 632 x 636 i x=1282,5.
LOMMER = {}            # {del-id: [(cx, cy, lengde, bredde)]}

# Deluttrekk for sim-modellene: DELER_BARE gir en GLB med kun de oppgitte
# imos-del-ID-ene (en skuffegruppe), DELER_UNNTATT gir resten (korpuset).
# Deler uten BT-id (hvitevarer, romskall) foelger korpuset.
BARE = {d for d in (os.environ.get("DELER_BARE") or "").split(",") if d}
UNNTATT = {d for d in (os.environ.get("DELER_UNNTATT") or "").split(",") if d}


def les_pxm(sti):
    import xml.etree.ElementTree as ET
    data = {}
    for part in ET.parse(sti).getroot().iter("part"):
        kanter = {}
        for e in part.iter("edge"):
            navn = e.get("name") or ""
            if e.get("machining") == "edgebanded" and navn and not navn.startswith("PRF_"):
                kanter[int(e.get("cid"))] = navn
        data[part.get("id")] = kanter
        lom = []
        for op in part.iter("operation"):
            if (op.get("type") or "").strip() != "pocket rect":
                continue
            a = {at.get("name"): at.get("value") for at in op.iter("attribute")}
            if (a.get("through") or "no") != "yes":
                continue
            tr = op.find("transform")
            if tr is None:
                continue
            try:
                lom.append((float(tr.get("x")), float(tr.get("y")),
                            float(a.get("length") or 0), float(a.get("width") or 0)))
            except (TypeError, ValueError):
                continue
        if lom:
            LOMMER[part.get("id")] = lom
    return data


def del_id(coord):
    m = re.match(r"BT(\d+)CO$", (coord or {}).get("_name") or "")
    return m.group(1) if m else None


def i_lomme(pts, poly, lommer, margin=4.0):
    """Sant naar flatens tyngdepunkt ligger inne i en gjennomgaaende utfresing.
    Marginen gjoer at de ekte sideflatene i kanten av hullet blir staaende."""
    idx = [v for v in poly if 0 <= v < len(pts)]
    if not idx:
        return False
    c = pts[idx].mean(axis=0)
    for cx, cy, lengde, bredde in lommer:
        if abs(c[0] - cx) < lengde / 2 - margin and abs(c[1] - cy) < bredde / 2 - margin:
            return True
    return False


def sjekk_pxm(pxm, wrl):
    """Tom streng hvis PXM-en passer til VRML-en, ellers en forklaring.
    Del-ID-ene gjenbrukes naar tegningen endres, saa en gammel PXM kan gi kantlist
    paa feil del. Krever at hver del med kanter finnes i PXM med like mange kanter."""
    import xml.etree.ElementTree as ET
    if os.path.getmtime(pxm) < os.path.getmtime(wrl) - 1800:
        return "PXM er eldre enn VRML-eksporten (mer enn 30 min)."
    tekst = open(wrl, "r", encoding="utf-8", errors="replace").read()
    antall = {}
    for pid in re.findall(r"DEF Edge\d+ Transform\{children\[Shape\{\s*appearance (?:USE|DEF) \w+\s*"
                          r"geometry IndexedFaceSet\{[^}]*?coord (?:USE|DEF) BT(\d+)CO", tekst):
        antall[pid] = antall.get(pid, 0) + 1
    deler = {p.get("id"): len({e.get("cid") for e in p.iter("edge")})
             for p in ET.parse(pxm).getroot().iter("part")}
    mangler = [p for p in antall if p not in deler]
    ulike = [p for p in antall if p in deler and deler[p] != antall[p]]
    # Deler som ikke gaar i CNC (f.eks. kjoepte eller manuelt tilskaarne) mangler i PXM.
    # Det er greit naar PXM er nyere enn VRML – de blir bare staaende umerket.
    # Formede deler (buer) kan ha annet antall kantflater enn konturen i PXM – de hoppes over.
    avvik = len(mangler) + len(ulike)
    if avvik > max(3, 0.05 * len(antall)):
        return f"{len(mangler)} deler mangler i PXM, {len(ulike)} deler har ulikt antall kanter."
    if avvik:
        print(f"merk: {len(mangler)} deler finnes ikke i PXM (ikke CNC) og {len(ulike)} har ulikt "
              f"antall kanter – kantene deres merkes ikke", flush=True)
    HOPP_OVER.update(ulike)
    return ""


def kant_navn(app, kant, coord):
    """Materialnavn for en kantflate: «KANT:<kantlist>», med FRONT foran paa doerer.
    Tom streng naar kanten ikke har kantlist (eller PXM mangler)."""
    m = re.match(r"BT(\d+)CO$", (coord or {}).get("_name") or "")
    if not m or m.group(1) not in KANTDATA or m.group(1) in HOPP_OVER:
        return ""
    band = KANTDATA[m.group(1)].get(kant)
    if not band:
        return ""
    front = "FRONT " if "__FRONT__" in ((app or {}).get("_name") or "") else ""
    return front + "KANT:" + band


def appearance_key(app, kantnavn=""):
    if app is None:
        return ("default", (0.8, 0.8, 0.8), 0.0, None, kantnavn)
    mat = app.get("material") or {}
    dc = mat.get("diffuseColor", [0.8, 0.8, 0.8])
    dc = dc if isinstance(dc, list) else [dc, dc, dc]
    tr = mat.get("transparency", 0.0)
    tr = tr if isinstance(tr, float) else 0.0
    tex = app.get("texture") or {}
    url = tex.get("url") if isinstance(tex, dict) else None
    front = "FRONT" if "__FRONT__" in (app.get("_name") or "") else ""
    navn = kantnavn or ("FRONT" if front else "")
    return (front or app.get("_type", "A"), tuple(round(c, 4) for c in dc[:3]), round(tr, 3), url, navn)


# imos eksporterer snitt- og fasademarkoerer (flagg, etiketter) som egne noder,
# skalert 20x og plassert titalls meter unna modellen. De skal ikke med.
ANNOT = re.compile(r"imos(flag|label)", re.I)


KANTNODE = re.compile(r"^Edge(\d+)$")

# Beslag og hvitevarer ligger ikke paa en BT<id>CO-node, men under en egen
# Transform «Purch<id>» der id-en er raden i imos sin IDBPURCH. De maa kunne
# foelge en skuffegruppe, ellers blir grepet staaende igjen naar skuffen aapnes.
PURCHNODE = re.compile(r"^Purch(\d+)$")


def walk(node, mat, buckets, stats, kant=0, purch=None):
    if not isinstance(node, dict):
        return
    nm = node.get("_name")
    if nm and ANNOT.search(nm):
        stats["annot"] = stats.get("annot", 0) + 1
        return
    t = node.get("_type")
    if t in ("Transform", "Group", "Collision", "Anchor", "Billboard"):
        if t == "Transform":
            mat = mat @ transform_matrix(node)
        km = KANTNODE.match(nm or "")
        if km:
            kant = int(km.group(1))
        pm = PURCHNODE.match(nm or "")
        if pm:
            purch = pm.group(1)
        for ch in node.get("children", []) or []:
            walk(ch, mat, buckets, stats, kant, purch)
        return
    if t == "Shape":
        geo = node.get("geometry")
        if not isinstance(geo, dict) or geo.get("_type") != "IndexedFaceSet":
            return
        coord = geo.get("coord")
        if not isinstance(coord, dict):
            return
        pts = coord.get("point")
        ci = geo.get("coordIndex")
        if not pts or not ci:
            return
        if BARE or UNNTATT:
            pid = del_id(coord) or purch
            if BARE and pid not in BARE:
                return
            if UNNTATT and pid in UNNTATT:
                return
        pts = np.asarray(pts, dtype=np.float64).reshape(-1, 3)
        ci = [int(v) for v in ci]

        tcn = geo.get("texCoord")
        tc = np.asarray(tcn.get("point"), dtype=np.float32).reshape(-1, 2) if isinstance(tcn, dict) and tcn.get("point") else None
        tci = [int(v) for v in geo.get("texCoordIndex", [])] or None

        kn = kant_navn(node.get("appearance"), kant, coord) if kant else ""
        key = appearance_key(node.get("appearance"), kn)
        if kn:
            stats["kant"] = stats.get("kant", 0) + 1
        b = buckets.setdefault(key, Bucket())

        hom = np.hstack([pts, np.ones((len(pts), 1))])
        world = (mat @ hom.T).T[:, :3]

        faces, cur, curt = [], [], []
        for k, v in enumerate(ci):
            if v == -1:
                if len(cur) >= 3:
                    faces.append((cur, curt))
                cur, curt = [], []
            else:
                cur.append(v)
                if tci is not None and k < len(tci):
                    curt.append(tci[k])
        if len(cur) >= 3:
            faces.append((cur, curt))

        lom = LOMMER.get(del_id(coord)) if not kant else None
        if lom:
            foer = len(faces)
            faces = [f for f in faces if not i_lomme(pts, f[0], lom)]
            stats["lomme"] = stats.get("lomme", 0) + (foer - len(faces))

        tp, tu = [], []
        for poly, polyt in faces:
            for j in range(1, len(poly) - 1):
                hj, uv3 = [], []
                for a in (0, j, j + 1):
                    vi = poly[a]
                    if vi >= len(world):
                        break
                    hj.append(world[vi])
                    if tc is not None and polyt and a < len(polyt) and polyt[a] < len(tc):
                        u, vv = tc[polyt[a]]
                        uv3.append((float(u), float(-vv)))
                    else:
                        uv3.append((0.0, 0.0))
                if len(hj) == 3:
                    tp.append(hj); tu.append(uv3)
        if tp and not kant:
            ny_p, ny_u = tett_sprekker(np.asarray(tp, float), np.asarray(tu, float))
            if len(ny_p):
                stats["sprekk"] = stats.get("sprekk", 0) + len(ny_p)
                tp += list(ny_p); tu += list(ny_u)
        for hj, uv3 in zip(tp, tu):
            for q, uv in zip(hj, uv3):
                b.idx.append(len(b.pos)); b.pos.append(np.asarray(q)); b.uv.append((float(uv[0]), float(uv[1])))
        stats["shapes"] += 1
        return
    for ch in node.get("children", []) or []:
        walk(ch, mat, buckets, stats, kant)


def tett_sprekker(T, U, bredde=3.0):
    """imos sin egen trekantdeling kan etterlate smale sprekker i plane flater (C017 hylleplater
    21.12.2026: kile inntil 4 mm fra hakk til hakk, synlig som skraa strek). Per plan i delen:
    lukking (buffer ut/inn) av trekantunionen finner smale aapninger. En aapning fylles bare naar
    ingen annen flate i delen (vegg i et spor/fals) ligger langs kantene – ekte spor beholdes.
    Returnerer bare NYE trekanter (pos, uv); eksisterende geometri roeres ikke."""
    try:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union
        from shapely import constrained_delaunay_triangles
    except Exception:
        return [], []
    N = np.cross(T[:, 1] - T[:, 0], T[:, 2] - T[:, 0]); L = np.linalg.norm(N, axis=1)
    ok = L > 1e-3
    if ok.sum() < 3:
        return [], []
    Nn = np.zeros_like(N); Nn[ok] = N[ok] / L[ok, None]
    grupper = {}
    for i in np.nonzero(ok)[0]:
        n = Nn[i]; key = (tuple(np.round(n, 3)), round(float(np.dot(n, T[i, 0])), 1))
        grupper.setdefault(key, []).append(i)
    ut_p, ut_u = [], []
    for (nk, d), ids in grupper.items():
        if len(ids) < 3:
            continue
        n = np.asarray(nk, float); n /= np.linalg.norm(n)
        e1 = np.cross(n, [1.0, 0, 0] if abs(n[0]) < 0.9 else [0, 1.0, 0]); e1 /= np.linalg.norm(e1)
        e2 = np.cross(n, e1)
        o = T[ids[0], 0]
        P2 = np.stack([(T[ids] - o) @ e1, (T[ids] - o) @ e2], axis=-1)
        uni = unary_union([Polygon(tr) for tr in P2])
        lukket = uni.buffer(bredde, join_style=2).buffer(-bredde, join_style=2)
        tillegg = lukket.difference(uni)
        if tillegg.is_empty or tillegg.area < 1.0:
            continue
        andre = np.array([i for i in np.nonzero(ok)[0] if i not in set(ids)], int)
        biter = getattr(tillegg, "geoms", [tillegg])
        for bit in biter:
            if bit.geom_type != "Polygon" or bit.area < 1.0:
                continue
            # vegg-test: midtpunkt av lange kanter paa biten – ligger en annen flate i delen der, er det et spor
            vegg = False
            ks = np.asarray(bit.exterior.coords)
            if max(np.linalg.norm(b2 - a2) for a2, b2 in zip(ks[:-1], ks[1:])) < 20.0:
                continue      # runde hull (hyllestift, hengsel) og smaa lommer: ikke en sprekk
            for a2, b2 in zip(ks[:-1], ks[1:]):
                if np.linalg.norm(b2 - a2) < 5.0 or not len(andre):
                    continue
                m2 = (a2 + b2) / 2; m3 = o + m2[0] * e1 + m2[1] * e2
                A, B, C = T[andre, 0], T[andre, 1], T[andre, 2]
                nn = Nn[andre]; dist = np.abs(np.einsum("ij,ij->i", m3 - A, nn))
                naer = dist < 0.3
                if not naer.any():
                    continue
                for k in np.nonzero(naer)[0]:
                    v0, v1, v2 = C[k] - A[k], B[k] - A[k], m3 - A[k]
                    d00, d01, d02, d11, d12 = v0 @ v0, v0 @ v1, v0 @ v2, v1 @ v1, v1 @ v2
                    den = d00 * d11 - d01 * d01
                    if abs(den) < 1e-9: continue
                    uu = (d11 * d02 - d01 * d12) / den; vv = (d00 * d12 - d01 * d02) / den
                    if uu >= -1e-3 and vv >= -1e-3 and uu + vv <= 1 + 1e-3:
                        vegg = True; break
                if vegg: break
            if vegg:
                continue
            # UV: affin tilpasning fra planets trekanter (2D -> uv)
            X = np.hstack([P2.reshape(-1, 2), np.ones((len(ids) * 3, 1))]); Y = U[ids].reshape(-1, 2)
            M, *_ = np.linalg.lstsq(X, Y, rcond=None)
            for tri2 in getattr(constrained_delaunay_triangles(bit), "geoms", []):
                c = np.asarray(tri2.exterior.coords)[:3]
                p3 = o + c[:, :1] * e1 + c[:, 1:2] * e2
                if np.dot(np.cross(p3[1] - p3[0], p3[2] - p3[0]), n) < 0:
                    p3 = p3[[0, 2, 1]]; c = c[[0, 2, 1]]
                ut_p.append(p3); ut_u.append(np.hstack([c, np.ones((3, 1))]) @ M)
    return ut_p, ut_u


# ---------------------------------------------------------------- glb
SRC_DIR = ""


def drop_outliers(buckets, lo=0.5, hi=99.5, margin=0.25):
    """Fjerner trekanter som ligger langt utenfor hovedmassen (imos legger av og til
    hjelpegeometri titalls meter unna, som ellers krymper modellen til et punkt)."""
    allpos = np.vstack([np.asarray(b.pos) for b in buckets.values() if b.pos])
    p_lo = np.percentile(allpos, lo, axis=0)
    p_hi = np.percentile(allpos, hi, axis=0)
    span = np.maximum(p_hi - p_lo, 1.0)
    lo_b, hi_b = p_lo - span * margin, p_hi + span * margin
    fjernet = 0
    for b in buckets.values():
        if not b.pos:
            continue
        pos = np.asarray(b.pos)
        ok_v = np.all((pos >= lo_b) & (pos <= hi_b), axis=1)
        idx = np.asarray(b.idx).reshape(-1, 3)
        keep_tri = ok_v[idx].all(axis=1)
        fjernet += int((~keep_tri).sum())
        idx = idx[keep_tri].ravel()
        used = np.unique(idx)
        remap = np.full(len(pos), -1, dtype=np.int64)
        remap[used] = np.arange(len(used))
        b.pos = [pos[i] for i in used]
        b.uv = [b.uv[i] for i in used]
        b.idx = remap[idx].tolist()
    print(f"filtrert bort {fjernet} trekanter utenfor hovedmassen", flush=True)
    print(f"  ramme: {lo_b.round(0)} .. {hi_b.round(0)}", flush=True)


def drop_outside_room(buckets, margin=150.0):
    """Fjerner trekanter som ligger utenfor romskallet (stoerste boks i modellen).
    imos legger av og til hjelpegeometri langt utenfor rommet."""
    best, bvol = None, 0
    for b in buckets.values():
        if not b.pos:
            continue
        p = np.asarray(b.pos)
        sz = p.max(axis=0) - p.min(axis=0)
        if sz[0] * sz[1] > bvol:      # romskallet er bredest og hoeyest
            bvol, best = sz[0] * sz[1], (p.min(axis=0) - margin, p.max(axis=0) + margin)
    if best is None:
        return
    lo_b, hi_b = best
    fjernet = 0
    for b in buckets.values():
        if not b.pos:
            continue
        pos = np.asarray(b.pos)
        ok_v = np.all((pos >= lo_b) & (pos <= hi_b), axis=1)
        idx = np.asarray(b.idx).reshape(-1, 3)
        keep = ok_v[idx].all(axis=1)
        fjernet += int((~keep).sum())
        idx = idx[keep].ravel()
        used = np.unique(idx)
        remap = np.full(len(pos), -1, dtype=np.int64)
        remap[used] = np.arange(len(used))
        b.pos = [pos[i] for i in used]
        b.uv = [b.uv[i] for i in used]
        b.idx = remap[idx].tolist()
    print(f"fjernet {fjernet} trekanter utenfor rommet", flush=True)

def drop_shell(buckets):
    """Fjerner romskallet: materialgrupper som dekker hele rommet i bredde og dybde
    OG er full romhoeyde. Gulvet (tynt i hoeyden) beholdes som underlag."""
    allpos = np.vstack([np.asarray(b.pos) for b in buckets.values() if b.pos])
    gx = allpos[:, 0].max() - allpos[:, 0].min()
    gz = allpos[:, 2].max() - allpos[:, 2].min()
    for key in list(buckets):
        b = buckets[key]
        if not b.pos:
            continue
        pos = np.asarray(b.pos)
        sz = pos.max(axis=0) - pos.min(axis=0)
        if sz[0] > 0.9 * gx and sz[2] > 0.9 * gz and sz[1] > 500:
            print(f"  fjerner romskall-gruppe ({len(pos)} vertekser, {sz.round(0)})", flush=True)
            del buckets[key]


def drop_ceiling(buckets, band=250.0):
    """Fjerner vannrette flater oeverst i modellen (himling), slik at man ser ned i rommet."""
    allpos = np.vstack([np.asarray(b.pos) for b in buckets.values() if b.pos])
    ytop = allpos[:, 1].max()
    fjernet = 0
    for b in buckets.values():
        if not b.pos:
            continue
        pos = np.asarray(b.pos)
        idx = np.asarray(b.idx).reshape(-1, 3)
        a, c, d = pos[idx[:, 0]], pos[idx[:, 1]], pos[idx[:, 2]]
        n = np.cross(c - a, d - a)
        ln = np.linalg.norm(n, axis=1)
        ln[ln == 0] = 1.0
        vannrett = np.abs(n[:, 1] / ln) > 0.9
        hoyt = (pos[idx, 1] > ytop - band).all(axis=1)
        drop = vannrett & hoyt
        fjernet += int(drop.sum())
        idx = idx[~drop].ravel()
        used = np.unique(idx)
        remap = np.full(len(pos), -1, dtype=np.int64)
        remap[used] = np.arange(len(used))
        b.pos = [pos[i] for i in used]
        b.uv = [b.uv[i] for i in used]
        b.idx = remap[idx].tolist()
    print(f"fjernet {fjernet} himlingstrekanter (over y={ytop-band:.0f})", flush=True)


def resolve_tex(url):
    if not url:
        return None
    p = url
    for a, b in TEX_ROOT_MAP:
        if p.lower().startswith(a.lower()):
            p = b + p[len(a):]
            break
    if p.startswith(".\\") or p.startswith("./"):       # VR Link: relativ til .wrl
        p = os.path.join(SRC_DIR, p[2:].replace("/", os.sep))
    elif not os.path.isabs(p):
        p = os.path.join(SRC_DIR, p.replace("/", os.sep))
    o = TEX_OVERRIDE.get(os.path.basename(p).lower())
    if o: p = o
    return p if os.path.exists(p) else None


def build_glb(buckets, out_path):
    bin_parts, views, accessors, materials, meshes_prims = [], [], [], [], []
    images, textures, samplers = [], [], []
    tex_cache, offset = {}, 0

    def add_view(data, target=None):
        nonlocal offset
        pad = (-len(data)) % 4
        data = data + b"\x00" * pad
        bin_parts.append(data)
        v = {"buffer": 0, "byteOffset": offset, "byteLength": len(data) - pad}
        if target:
            v["target"] = target
        views.append(v)
        offset += len(data)
        return len(views) - 1

    for key, b in buckets.items():
        if not b.pos:
            continue
        pos = np.asarray(b.pos, dtype=np.float32)
        uv = np.asarray(b.uv, dtype=np.float32)
        # slaa sammen identiske vertekser (posisjon + uv) og bygg indeks paa nytt
        combo = np.hstack([pos, uv])
        _, first, inv = np.unique(combo, axis=0, return_index=True, return_inverse=True)
        order = np.argsort(first)
        remap = np.empty(len(first), dtype=np.uint32)
        remap[order] = np.arange(len(first), dtype=np.uint32)
        idx = remap[inv.ravel()].astype(np.uint32)
        keep = first[order]
        pos, uv = pos[keep], uv[keep]

        vp = add_view(pos.tobytes(), 34962)
        accessors.append({"bufferView": vp, "componentType": 5126, "count": len(pos),
                          "type": "VEC3", "min": pos.min(axis=0).tolist(),
                          "max": pos.max(axis=0).tolist()})
        a_pos = len(accessors) - 1

        vt = add_view(uv.tobytes(), 34962)
        accessors.append({"bufferView": vt, "componentType": 5126, "count": len(uv), "type": "VEC2"})
        a_uv = len(accessors) - 1

        vi = add_view(idx.tobytes(), 34963)
        accessors.append({"bufferView": vi, "componentType": 5125, "count": len(idx), "type": "SCALAR"})
        a_idx = len(accessors) - 1

        typ, rgb, transp, url, navn = key
        pbr = {"baseColorFactor": [rgb[0], rgb[1], rgb[2], 1.0 - transp],
               "metallicFactor": 0.0, "roughnessFactor": 0.75}

        local = resolve_tex(url)
        if local:
            if local not in tex_cache:
                im = Image.open(local).convert("RGB")
                if max(im.size) > MAX_TEX:
                    im.thumbnail((MAX_TEX, MAX_TEX), Image.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=90)
                iv = add_view(buf.getvalue())
                images.append({"bufferView": iv, "mimeType": "image/jpeg"})
                if not samplers:
                    samplers.append({"wrapS": 10497, "wrapT": 10497})
                textures.append({"source": len(images) - 1, "sampler": 0})
                tex_cache[local] = len(textures) - 1
            pbr["baseColorTexture"] = {"index": tex_cache[local]}
            t = TEX_TINT.get(os.path.basename(url or "").lower(), [1.0, 1.0, 1.0])
            pbr["baseColorFactor"] = [t[0], t[1], t[2], 1.0 - transp]

        m = {"name": navn, "pbrMetallicRoughness": pbr, "doubleSided": False}
        if transp > 0.01:
            m["alphaMode"] = "BLEND"
        materials.append(m)

        meshes_prims.append({"attributes": {"POSITION": a_pos, "TEXCOORD_0": a_uv},
                             "indices": a_idx, "material": len(materials) - 1})

    binary = b"".join(bin_parts)
    gltf = {
        "asset": {"version": "2.0", "generator": "Faginnredning wrl2glb"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": meshes_prims}],
        "materials": materials,
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary)}],
    }
    if images:
        gltf["images"], gltf["textures"], gltf["samplers"] = images, textures, samplers

    js = json.dumps(gltf, separators=(",", ":")).encode()
    js += b" " * ((-len(js)) % 4)
    binary += b"\x00" * ((-len(binary)) % 4)
    total = 12 + 8 + len(js) + 8 + len(binary)
    with open(out_path, "wb") as f:
        f.write(struct.pack("<III", 0x46546C67, 2, total))
        f.write(struct.pack("<II", len(js), 0x4E4F534A)); f.write(js)
        f.write(struct.pack("<II", len(binary), 0x004E4942)); f.write(binary)
    return total, len(meshes_prims), sum(len(b.pos) for b in buckets.values())


def main():
    global SRC_DIR
    src, dst = sys.argv[1], sys.argv[2]
    SRC_DIR = os.path.dirname(os.path.abspath(src))
    import glob
    pxm = sys.argv[3] if len(sys.argv) > 3 else next(iter(sorted(glob.glob(
        os.path.join(SRC_DIR, "PXM", "PXM_*_CADOUTPUT.xml")))), None)
    if pxm and os.path.exists(pxm):
        # KANT_TVING=1 hopper over kontrollen – KUN for lokal test, aldri for kundesider
        feil = "" if os.environ.get("KANT_TVING") == "1" else sjekk_pxm(pxm, src)
        if feil:
            print("ADVARSEL: PXM passer ikke til modellen, kantlist blir IKKE merket. " + feil +
                  " Eksporter PXM paa nytt fra imos samtidig med VR Link.", flush=True)
        else:
            KANTDATA.update(les_pxm(pxm))
            print(f"kantlist fra {os.path.basename(pxm)}: {len(KANTDATA)} deler", flush=True)
    else:
        print("ADVARSEL: fant ingen PXM-fil – kantlist blir ikke merket", flush=True)
    text = open(src, "r", encoding="utf-8", errors="replace").read()
    print(f"leser {os.path.getsize(src)/1e6:.1f} MB ...", flush=True)
    toks = tokenize(text)
    print(f"{len(toks):,} tokens", flush=True)

    p, defs, roots = P(toks), {}, []
    while p.peek() is not None:
        before = p.i
        try:
            roots.append(parse_node(p, defs))
        except Exception as e:
            print("parsefeil:", e)
            break
        if p.i == before:
            p.i += 1

    buckets, stats = {}, {"shapes": 0}
    for r in roots:
        walk(r, np.eye(4), buckets, stats)
    print(f"{stats['shapes']} shapes -> {len(buckets)} materialgrupper "
          f"({stats.get('annot', 0)} annotasjonsnoder hoppet over, {stats.get('kant', 0)} kanter med kantlist)", flush=True)
    if BARE:
        # En skuffegruppe er bare noen faa deler – rom-, himlings- og skallfiltrene
        # regner ut grensene sine fra modellens egen utstrekning og ville spist
        # opp geometri her. Korpuset (DELER_UNNTATT) filtreres som vanlig.
        print("deluttrekk: hopper over rom-, himlings- og skallfilter", flush=True)
    else:
        drop_outside_room(buckets)
        drop_ceiling(buckets)
        drop_shell(buckets)

    size, prims, verts = build_glb(buckets, dst)
    print(f"GLB: {size/1e6:.2f} MB | {prims} primitiver | {verts:,} vertekser")


if __name__ == "__main__":
    main()





