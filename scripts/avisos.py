"""Metanoia: envía los recordatorios (notificaciones) a los teléfonos.

Lo ejecuta GitHub Actions cada 15 minutos (.github/workflows/avisos.yml).
Lee de Firestore los dispositivos que activaron los recordatorios y envía:
  - devo:     devocional del día, desde las 8:00 (hora del teléfono)
  - verdad:   la «Verdad para repetir» del día, desde las 21:00
  - inactivo: si pasan 7 días sin un registro nuevo (a partir de las 19:00)
  - informe:  si pasan 13 días desde el último informe enviado (a partir de las 19:00)
Cada aviso se envía una sola vez: la fecha de envío queda guardada en el campo «avisos» de cada usuario.
Los avisos nunca incluyen lo que la persona escribió.

Secretos necesarios en GitHub: FIREBASE_SA (JSON de la cuenta de servicio) y VAPID_PRIVATE.
"""
import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

APP = 'https://jvejarh-bit.github.io/renovar/'
AQUI = os.path.dirname(os.path.abspath(__file__))
DEVOS = json.load(open(os.path.join(AQUI, '..', 'devocionales.json'), encoding='utf-8'))

VENTANAS = {'devo': (8, 11), 'verdad': (21, 24), 'inactivo': (19, 22), 'informe': (19, 22)}
DIAS_INACTIVO, DIAS_INFORME = 7, 13


def fecha(s):
    """ISO (con o sin hora) -> datetime con zona, o None."""
    if not s or not isinstance(s, str):
        return None
    try:
        d = dt.datetime.fromisoformat(s.replace('Z', '+00:00'))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def zona(nombre):
    try:
        return ZoneInfo(nombre or 'America/Santiago')
    except Exception:
        return ZoneInfo('America/Santiago')


def mensajes(user, ahora):
    """Devuelve [(tipo, payload, [ids de dispositivo])] para un usuario, en este momento."""
    disps = {k: v for k, v in (user.get('dispositivos') or {}).items() if isinstance(v, dict) and v.get('activo') and v.get('sub')}
    if not disps:
        return []
    tz = zona(next(iter(disps.values())).get('tz'))
    local = ahora.astimezone(tz)
    hoy = local.date().isoformat()
    avisos = user.get('avisos') or {}
    perfil = user.get('perfil') or {}
    ajustes = user.get('ajustes') or {}
    desde = min((fecha(d.get('desde')) for d in disps.values() if fecha(d.get('desde'))), default=ahora)
    out = []

    def quiere(t):
        return [k for k, d in disps.items() if (d.get('tipos') or {}).get(t, True)]

    def en_hora(t):
        a, b = VENTANAS[t]
        return a <= local.hour < b

    def dias_desde(*fechas):
        f = max([x for x in fechas if x] or [desde])
        return (local.date() - f.astimezone(tz).date()).days

    devo = DEVOS.get(local.strftime('%m-%d'))
    if devo and en_hora('devo') and avisos.get('devo') != hoy and quiere('devo'):
        out.append(('devo', {'title': 'Devocional', 'body': devo['titulo'] + ' · Lee ' + devo['lee'],
                             'url': APP + '#devocional', 'tag': 'devo-' + hoy}, quiere('devo')))
    if devo and en_hora('verdad') and avisos.get('verdad') != hoy and quiere('verdad'):
        out.append(('verdad', {'title': 'Verdad del día', 'body': devo['verdad'] + (' (' + devo['verdadRef'] + ')' if devo.get('verdadRef') else ''),
                               'url': APP + '#verdades', 'tag': 'verdad-' + hoy}, quiere('verdad')))
    if en_hora('inactivo') and avisos.get('inactivo') != hoy and quiere('inactivo'):
        n = dias_desde(fecha(perfil.get('ultimoRegistro')), fecha(avisos.get('inactivo')), desde)
        if n >= DIAS_INACTIVO:
            sin = dias_desde(fecha(perfil.get('ultimoRegistro')), desde)
            out.append(('inactivo', {'title': 'Registro',
                                     'body': 'Hace %d días que no escribes un registro. Cuando aparezca un pensamiento que te quite la paz, anótalo y responde con la verdad de Dios.' % sin,
                                     'url': APP + '#registros', 'tag': 'inactivo-' + hoy}, quiere('inactivo')))
    if en_hora('informe') and avisos.get('informe') != hoy and quiere('informe'):
        n = dias_desde(fecha(ajustes.get('lastSent')), fecha(avisos.get('informe')), desde)
        if n >= DIAS_INFORME:
            sin = dias_desde(fecha(ajustes.get('lastSent')), desde)
            out.append(('informe', {'title': 'Tu informe',
                                    'body': 'Han pasado %d días desde tu último informe. Compártelo con tu consejero para que pueda acompañarte.' % sin,
                                    'url': APP + '#enviar', 'tag': 'informe-' + hoy}, quiere('informe')))
    return out, hoy, disps


def correr(usuarios, enviar, guardar, ahora=None):
    """usuarios: iterable de (uid, datos). enviar(sub, payload) -> 'ok' | 'gone' | 'error'. guardar(uid, cambios)."""
    ahora = ahora or dt.datetime.now(dt.timezone.utc)
    total = 0
    for uid, user in usuarios:
        r = mensajes(user, ahora)
        if not r or not r[0]:
            continue
        lista, hoy, disps = r
        cambios = {}
        for tipo, payload, ids in lista:
            ok = False
            for i in ids:
                res = enviar(disps[i]['sub'], payload)
                if res == 'ok':
                    ok = True; total += 1
                elif res == 'gone':
                    cambios['dispositivos.%s.activo' % i] = False
            if ok:
                cambios['avisos.' + tipo] = hoy
        if cambios:
            guardar(uid, cambios)
    return total


def main():
    sa = os.environ.get('FIREBASE_SA', '').strip()
    vapid = os.environ.get('VAPID_PRIVATE', '').strip()
    if not sa or not vapid:
        print('Faltan los secretos FIREBASE_SA o VAPID_PRIVATE: no se envía nada.')
        return 0
    import firebase_admin
    from firebase_admin import credentials, firestore
    from pywebpush import webpush, WebPushException

    firebase_admin.initialize_app(credentials.Certificate(json.loads(sa)))
    db = firestore.client()

    def enviar(sub, payload):
        try:
            webpush(subscription_info=sub, data=json.dumps(payload, ensure_ascii=False), vapid_private_key=vapid,
                    vapid_claims={'sub': 'https://jvejarh-bit.github.io'}, ttl=6 * 3600)
            return 'ok'
        except WebPushException as e:
            code = getattr(e.response, 'status_code', None)
            print('push falló', code, str(e)[:120])
            return 'gone' if code in (404, 410) else 'error'
        except Exception as e:
            print('push falló', str(e)[:120])
            return 'error'

    def guardar(uid, cambios):
        db.collection('usuarios').document(uid).update(cambios)

    prueba = os.environ.get('PRUEBA', '').strip().lower()
    if prueba:
        # Envío de prueba: un aviso ahora mismo a los teléfonos de esa cuenta (por correo).
        # «ultimo»: el teléfono que activó los recordatorios más recientemente.
        if prueba == 'ultimo':
            todos = [(d.get('actualizado') or '', k, d) for doc in db.collection('usuarios').stream()
                     for k, d in ((doc.to_dict() or {}).get('dispositivos') or {}).items() if isinstance(d, dict) and d.get('activo') and d.get('sub')]
            disps = {max(todos)[1]: max(todos)[2]} if todos else {}
        else:
            from firebase_admin import auth
            uid = auth.get_user_by_email(prueba).uid
            user = db.collection('usuarios').document(uid).get().to_dict() or {}
            disps = {k: v for k, v in (user.get('dispositivos') or {}).items() if isinstance(v, dict) and v.get('activo') and v.get('sub')}
        print('Dispositivos con recordatorios activos:', len(disps))
        for k, d in disps.items():
            print(k, (d.get('sub') or {}).get('endpoint', '')[:40], enviar(d['sub'], {'title': 'Metanoia', 'body': 'Prueba: los recordatorios funcionan. ✓', 'url': APP, 'tag': 'prueba-' + dt.datetime.now().strftime('%Y%m%d%H%M%S')}))
        return 0
    usuarios = ((d.id, d.to_dict() or {}) for d in db.collection('usuarios').stream())
    n = correr(usuarios, enviar, guardar)
    print('Avisos enviados:', n)
    return 0


if __name__ == '__main__':
    sys.exit(main())
