#!/usr/bin/env python3
"""
Sincroniza la colección `catalogo_oficial_especies` de Cloud Firestore hacia
el repositorio GitHub `bestiario-catalogo`:

1. Lee las especies oficiales publicadas/editadas/eliminadas desde la app Android.
2. Extrae `imagenBase64` (portada) y `galeria[*].imagenBase64` a archivos reales
   JPG dentro de la carpeta `imagenes/`.
3. Actualiza `catalogo_oficial.json` preservando especies previas, aplicando
   altas/ediciones/bajas e incrementando `version` solo cuando hay cambios reales.
4. Limpia Cloud Firestore borrando los strings pesados de `imagenBase64` y dejando
   únicamente las URLs livianas de GitHub (`imagenUrl`), manteniendo Firestore
   siempre limpio y dentro del plan Spark gratuito.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

import firebase_admin
from firebase_admin import credentials, firestore

COLECCION_CATALOGO = "catalogo_oficial_especies"
CATALOGO_PATH = Path("catalogo_oficial.json")
IMAGENES_DIR = Path("imagenes")

GITHUB_REPO = os.environ.get("GITHUB_REPOSITORY", "MontoyaJose/bestiario-catalogo").strip()
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main").strip() or "main"
FORZAR_VERSION = os.environ.get("FORZAR_VERSION", "false").strip().lower() == "true"
BASE_IMAGENES_URL = f"https://raw.githubusercontent.com/{GITHUB_REPO}/{GITHUB_BRANCH}/imagenes/"


def inicializar_firestore() -> firestore.Client:
    raw_cred = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not raw_cred:
        raise RuntimeError(
            "Falta la variable de entorno FIREBASE_SERVICE_ACCOUNT. "
            "Agrégala como Secret en GitHub (Settings -> Secrets and variables -> Actions)."
        )

    if raw_cred.startswith("{"):
        cred_info = json.loads(raw_cred)
        cred = credentials.Certificate(cred_info)
    else:
        cred_path = Path(raw_cred)
        if not cred_path.is_file():
            raise RuntimeError(
                "FIREBASE_SERVICE_ACCOUNT no es un JSON válido ni una ruta de archivo existente."
            )
        cred = credentials.Certificate(str(cred_path))

    if not firebase_admin._apps:
        firebase_admin.initialize_app(cred)
    return firestore.client()


def slug_especie(texto: str) -> str:
    normalizado = unicodedata.normalize("NFKD", texto or "")
    sin_acentos = "".join(c for c in normalizado if not unicodedata.combining(c))
    limpio = re.sub(r"[^a-z0-9]+", "_", sin_acentos.lower()).strip("_")
    return limpio or f"especie_{int(time.time())}"


def clave_cientifica(nombre_cientifico: str) -> str:
    return (nombre_cientifico or "").strip().lower()


def decodificar_base64_imagen(cadena: str) -> bytes | None:
    if not cadena:
        return None
    limpia = cadena.strip()
    if "," in limpia and limpia.lower().startswith("data:image"):
        limpia = limpia.split(",", 1)[1].strip()
    if not limpia:
        return None
    try:
        datos = base64.b64decode(limpia, validate=False)
        return datos if datos else None
    except Exception as exc:
        print(f"[WARN] No se pudo decodificar Base64: {exc}", file=sys.stderr)
        return None


def guardar_imagen_si_cambio(destino: Path, contenido: bytes) -> bool:
    destino.parent.mkdir(parents=True, exist_ok=True)
    if destino.is_file():
        try:
            if destino.read_bytes() == contenido:
                return False
        except OSError:
            pass
    destino.write_bytes(contenido)
    return True


def eliminar_imagenes_especie(slug: str) -> int:
    if not IMAGENES_DIR.is_dir():
        return 0
    eliminadas = 0
    patrones = [f"{slug}_portada.jpg", f"{slug}_gal_*.jpg"]
    for patron in patrones:
        for archivo in IMAGENES_DIR.glob(patron):
            try:
                archivo.unlink()
                eliminadas += 1
            except OSError:
                pass
    return eliminadas


def referencia_relativa_o_url(url_o_nombre: str) -> str:
    valor = (url_o_nombre or "").strip()
    if not valor:
        return ""
    if valor.startswith(BASE_IMAGENES_URL):
        return valor[len(BASE_IMAGENES_URL):]
    return valor


def a_float_opcional(valor: Any) -> float | None:
    if valor is None or isinstance(valor, bool):
        return None
    try:
        return float(valor)
    except (TypeError, ValueError):
        return None


def a_int_era(valor: Any) -> int:
    try:
        era = int(valor)
    except (TypeError, ValueError):
        return 13
    return max(1, min(13, era))


def cargar_catalogo_existente() -> tuple[int, dict[str, dict[str, Any]]]:
    if not CATALOGO_PATH.is_file():
        return 1, {}
    try:
        contenido = json.loads(CATALOGO_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[WARN] No se pudo leer {CATALOGO_PATH}, se regenerará desde cero: {exc}")
        return 1, {}

    version = int(contenido.get("version", 1) or 1)
    especies_map: dict[str, dict[str, Any]] = {}
    for item in contenido.get("especies", []) or []:
        if not isinstance(item, dict):
            continue
        clave = clave_cientifica(item.get("nombreCientifico", ""))
        if clave:
            especies_map[clave] = item
    return version, especies_map


def construir_entrada_especie(
    data: dict[str, Any],
    existente: dict[str, Any] | None,
    imagen_portada_ref: str,
    galeria_json: list[dict[str, Any]],
) -> dict[str, Any]:
    ubicaciones_raw = data.get("ubicaciones") or []
    ubicaciones_json: list[dict[str, Any]] = []
    for u in ubicaciones_raw:
        if not isinstance(u, dict):
            continue
        etiqueta = str(u.get("etiqueta") or "").strip()
        lat = a_float_opcional(u.get("latitud"))
        lon = a_float_opcional(u.get("longitud"))
        if not etiqueta or lat is None or lon is None:
            continue
        ubicaciones_json.append(
            {
                "etiqueta": etiqueta,
                "latitud": round(max(-85.0, min(85.0, lat)), 5),
                "longitud": round(max(-180.0, min(180.0, lon)), 5),
                "esFosil": bool(u.get("esFosil", False)),
            }
        )

    if not ubicaciones_json and existente and "ubicaciones" not in data:
        ubicaciones_json = existente.get("ubicaciones", [])

    region_origen = str(data.get("regionOrigen") or "").strip()
    if not region_origen and ubicaciones_json:
        region_origen = "; ".join(u["etiqueta"] for u in ubicaciones_json)

    entrada: dict[str, Any] = {
        "nombreCientifico": str(data.get("nombreCientifico") or "").strip(),
        "nombreComun": str(data.get("nombreComun") or "").strip(),
        "reino": str(data.get("reino") or "Animalia").strip() or "Animalia",
        "filo": str(data.get("filo") or "Chordata").strip() or "Chordata",
        "clase": str(data.get("clase") or "Mammalia").strip() or "Mammalia",
        "orden": str(data.get("orden") or "").strip(),
        "familia": str(data.get("familia") or "").strip(),
        "dieta": str(data.get("dieta") or "OMNIVORO").strip() or "OMNIVORO",
        "esExtinto": bool(data.get("esExtinto", False)),
        "estadoConservacion": str(data.get("estadoConservacion") or "NO_EVALUADO").strip() or "NO_EVALUADO",
        "eraId": a_int_era(data.get("eraId", 13)),
        "aparicionMa": a_float_opcional(data.get("aparicionMa")),
        "extincionMa": a_float_opcional(data.get("extincionMa")),
        "regionOrigen": region_origen,
        "habitat": str(data.get("habitat") or "").strip(),
        "longitudMetros": a_float_opcional(data.get("longitudMetros")),
        "alturaMetros": a_float_opcional(data.get("alturaMetros")),
        "pesoKg": a_float_opcional(data.get("pesoKg")),
        "cubiertaCorporal": str(data.get("cubiertaCorporal") or "").strip(),
        "descripcionFisica": str(data.get("descripcionFisica") or "").strip(),
        "notasComportamiento": str(data.get("notasComportamiento") or "").strip(),
        "imagenPortada": imagen_portada_ref,
        "tipoSilueta": str(data.get("tipoSilueta") or "CUADRUPEDO").strip() or "CUADRUPEDO",
        "siluetaPersonalizada": str(data.get("siluetaPersonalizada") or "").strip(),
        "ancestroCientifico": str(data.get("ancestroCientifico") or "").strip(),
        "biomaVisual": str(data.get("biomaVisual") or "").strip(),
        "galeria": galeria_json,
        "ubicaciones": ubicaciones_json,
    }
    return entrada


def sincronizar() -> None:
    db = inicializar_firestore()
    version_anterior, especies_map = cargar_catalogo_existente()
    estado_previo_json = json.dumps(
        sorted(especies_map.values(), key=lambda x: x.get("nombreComun", "").lower()),
        ensure_ascii=False,
        sort_keys=True,
    )

    IMAGENES_DIR.mkdir(parents=True, exist_ok=True)

    docs = list(db.collection(COLECCION_CATALOGO).stream())
    print(f"Documentos encontrados en Firestore ({COLECCION_CATALOGO}): {len(docs)}")

    limpiezas_firestore: list[tuple[Any, dict[str, Any]]] = []
    especies_procesadas = 0
    especies_eliminadas = 0
    imagenes_escritas = 0

    for doc in docs:
        data = doc.to_dict() or {}
        nombre_cientifico = str(data.get("nombreCientifico") or "").strip()
        nombre_comun = str(data.get("nombreComun") or "").strip()
        clave = clave_cientifica(nombre_cientifico)
        if not clave:
            continue

        slug = slug_especie(nombre_cientifico)

        # 1) Si el admin marcó la especie como eliminada, quitarla del JSON y limpiar sus imágenes
        if bool(data.get("eliminado", False)):
            if clave in especies_map:
                del especies_map[clave]
                especies_eliminadas += 1
            eliminar_imagenes_especie(slug)
            continue

        if not nombre_comun:
            continue

        existente = especies_map.get(clave)
        actualizacion_fs: dict[str, Any] = {}

        # 2) Portada: migrar Base64 -> imagenes/<slug>_portada.jpg y programar limpieza en Firestore
        portada_b64 = str(data.get("imagenBase64") or "").strip()
        portada_url_actual = str(data.get("imagenUrl") or "").strip()
        imagen_portada_ref = ""

        if portada_b64:
            bytes_img = decodificar_base64_imagen(portada_b64)
            if bytes_img:
                archivo_portada = f"{slug}_portada.jpg"
                if guardar_imagen_si_cambio(IMAGENES_DIR / archivo_portada, bytes_img):
                    imagenes_escritas += 1
                imagen_portada_ref = archivo_portada
                actualizacion_fs["imagenBase64"] = ""
                actualizacion_fs["imagenUrl"] = f"{BASE_IMAGENES_URL}{archivo_portada}"
        elif portada_url_actual:
            imagen_portada_ref = referencia_relativa_o_url(portada_url_actual)
        elif existente:
            imagen_portada_ref = str(existente.get("imagenPortada") or "").strip()

        # 3) Galería: migrar cada Base64 -> imagenes/<slug>_gal_<idx>.jpg y reemplazar por URL en Firestore
        galeria_json: list[dict[str, Any]] = []
        if "galeria" in data:
            galeria_raw = data.get("galeria") or []
            galeria_limpia_fs: list[dict[str, Any]] = []
            hubo_base64_en_galeria = False

            for idx, item in enumerate(galeria_raw):
                if not isinstance(item, dict):
                    continue
                tipo_arte = str(item.get("tipoArte") or "Ilustración principal").strip() or "Ilustración principal"
                descripcion = str(item.get("descripcion") or "").strip()
                b64 = str(item.get("imagenBase64") or "").strip()
                url_item = str(item.get("imagenUrl") or "").strip()

                if b64:
                    bytes_gal = decodificar_base64_imagen(b64)
                    if bytes_gal:
                        archivo_gal = f"{slug}_gal_{idx}.jpg"
                        if guardar_imagen_si_cambio(IMAGENES_DIR / archivo_gal, bytes_gal):
                            imagenes_escritas += 1
                        url_publica_gal = f"{BASE_IMAGENES_URL}{archivo_gal}"
                        galeria_json.append(
                            {
                                "imagen": archivo_gal,
                                "tipoArte": tipo_arte,
                                "descripcion": descripcion,
                            }
                        )
                        galeria_limpia_fs.append(
                            {
                                "tipoArte": tipo_arte,
                                "descripcion": descripcion,
                                "imagenBase64": "",
                                "imagenUrl": url_publica_gal,
                            }
                        )
                        hubo_base64_en_galeria = True
                elif url_item:
                    galeria_json.append(
                        {
                            "imagen": referencia_relativa_o_url(url_item),
                            "tipoArte": tipo_arte,
                            "descripcion": descripcion,
                        }
                    )
                    galeria_limpia_fs.append(
                        {
                            "tipoArte": tipo_arte,
                            "descripcion": descripcion,
                            "imagenBase64": "",
                            "imagenUrl": url_item,
                        }
                    )

            if hubo_base64_en_galeria:
                actualizacion_fs["galeria"] = galeria_limpia_fs
        elif existente:
            galeria_json = existente.get("galeria", [])

        # 4) Guardar ficha consolidada en el mapa del catálogo oficial
        especies_map[clave] = construir_entrada_especie(
            data=data,
            existente=existente,
            imagen_portada_ref=imagen_portada_ref,
            galeria_json=galeria_json,
        )
        especies_procesadas += 1

        if actualizacion_fs:
            actualizacion_fs["migradoAGithubEn"] = int(time.time() * 1000)
            limpiezas_firestore.append((doc.reference, actualizacion_fs))

    especies_ordenadas = sorted(
        especies_map.values(),
        key=lambda x: str(x.get("nombreComun") or "").lower(),
    )
    estado_nuevo_json = json.dumps(especies_ordenadas, ensure_ascii=False, sort_keys=True)
    hubo_cambios = (estado_nuevo_json != estado_previo_json) or (imagenes_escritas > 0) or (not CATALOGO_PATH.is_file())

    nueva_version = version_anterior + 1 if (hubo_cambios or FORZAR_VERSION) else version_anterior

    if hubo_cambios or FORZAR_VERSION:
        payload_catalogo = {
            "version": nueva_version,
            "baseImagenesUrl": BASE_IMAGENES_URL,
            "especies": especies_ordenadas,
        }
        CATALOGO_PATH.write_text(
            json.dumps(payload_catalogo, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Catálogo actualizado -> versión {nueva_version} ({len(especies_ordenadas)} especies).")
    else:
        print(f"Catálogo sin cambios (se mantiene versión {version_anterior}).")

    # 5) Limpiar Base64 en Firestore solo después de haber escrito las imágenes y el JSON en disco
    for doc_ref, campos in limpiezas_firestore:
        doc_ref.update(campos)

    print(
        f"Resumen: {especies_procesadas} especies activas procesadas, "
        f"{especies_eliminadas} eliminadas, "
        f"{imagenes_escritas} imágenes migradas a GitHub, "
        f"{len(limpiezas_firestore)} documentos limpiados en Firestore."
    )


if __name__ == "__main__":
    sincronizar()
