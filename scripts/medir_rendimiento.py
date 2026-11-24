"""
PFG: Diseño, implementación y evaluación de un sistema de visión artificial con feedback auditivo para la mejora de
la técnica en ejercicios posturales. UNED

Medición del rendimiento en tiempo real.


Uso:
    python scripts/medir_rendimiento.py --camara 0
    python scripts/medir_rendimiento.py --camara 0 --vista frontal --segundos 120
    python scripts/medir_rendimiento.py --video pino1.mp4 pino2.mp4 --repetir 5
"""

from __future__ import annotations

import argparse
import math
import statistics
from collections import Counter
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

from core.analysis.handstand_analyzer import HandstandAnalyzer  # noqa: E402
from core.config.thresholds import load_thresholds  # noqa: E402
from core.feedback.audio_player import AudioPlayer  # noqa: E402
from core.feedback.feedback_engine import FeedbackEngine  # noqa: E402
from core.feedback.message_catalog import load_catalog  # noqa: E402
from core.models.calibration_status import ThresholdsApplied  # noqa: E402
from core.models.view_mode import ViewMode  # noqa: E402
from core.services.session_service import SessionService  # noqa: E402
from core.vision.frame_source import CapturedFrame, EndOfVideoError  # noqa: E402
from core.vision.pose_detector import PoseDetectorError  # noqa: E402

FPS_MINIMO = 15.0           # NFR-02
LATENCIA_MAXIMA_MS = 100.0  # NFR-23
VENTANA_MAXIMA = 3          # NFR-24, en fotogramas


@dataclass
class Medicion:
    duracion_s: float = 0.0
    tiempos_ms: list[float] = field(default_factory=list)   # por fotograma
    avisos_ms: list[float] = field(default_factory=list)    # fotogramas con aviso
    en_pino: int = 0       # fotogramas en que el sistema detecta el pino
    con_error: int = 0     # fotogramas en pino con algún error por encima del umbral
    puntuaciones: list[float] = field(default_factory=list)  # alineación en pino
    mensajes: Counter = field(default_factory=Counter)       # veces que suena cada aviso


class VideosEncadenados:
    # Varios vídeos, o el mismo varias veces, como una sola fuente. Las marcas
    # de tiempo continúan de un vídeo al siguiente porque el estimador de pose
    # y el motor de feedback exigen que crezcan siempre.

    def __init__(self, rutas, repeticiones=1, fabrica=None):
        self._pendientes = [ruta for _ in range(repeticiones) for ruta in rutas]
        self._fabrica = fabrica or _abrir_video
        self._actual = None
        self._desfase = 0
        self._ultima = None

    def open(self):
        self._siguiente()

    def read(self):
        while self._actual is not None:
            try:
                captura = self._actual.read()
            except EndOfVideoError:
                self._siguiente()
                continue
            self._ultima = captura.timestamp_ms + self._desfase
            return CapturedFrame(image=captura.image, timestamp_ms=self._ultima)
        raise EndOfVideoError("No quedan vídeos.")

    def close(self):
        if self._actual is not None:
            self._actual.close()
            self._actual = None

    def _siguiente(self):
        if self._actual is not None:
            if self._ultima is not None:
                # El vídeo siguiente empieza un fotograma después del último.
                self._desfase = self._ultima + round(1000.0 / self._actual.fps)
            self.close()
        if self._pendientes:
            self._actual = self._fabrica(self._pendientes.pop(0))
            self._actual.open()


def _abrir_video(ruta):
    from core.vision.video_file_capture import VideoFileCapture

    return VideoFileCapture(ruta, realtime=True)


def medir(fuente, detector, servicio, *, segundos=None, al_fotograma=None, reloj=time.perf_counter):
    # Bucle de medición. al_fotograma recibe la captura y el resultado; si
    # devuelve False, la medición termina.

    medicion = Medicion()
    inicio = reloj()
    servicio.start()
    try:
        while segundos is None or reloj() - inicio < segundos:
            try:
                captura = fuente.read()
            except EndOfVideoError:
                break
            t0 = reloj()
            try:
                puntos = detector.detect(captura.image, captura.timestamp_ms)
            except PoseDetectorError:
                if not servicio.note_failure():
                    break
                continue
            resultado = servicio.process(puntos)
            ms = (reloj() - t0) * 1000.0
            medicion.tiempos_ms.append(ms)
            if resultado.analysis.in_handstand:
                medicion.en_pino += 1
                if resultado.analysis.alignment_score is not None:
                    medicion.puntuaciones.append(resultado.analysis.alignment_score)
                if resultado.analysis.active_errors:
                    medicion.con_error += 1
            # El aviso empieza a sonar dentro de process(), así que este tiempo
            # incluye la estimación, el análisis y el arranque de la locución.
            if resultado.feedback.emitted:
                medicion.avisos_ms.append(ms)
                medicion.mensajes[resultado.feedback.message.text] += 1
            if al_fotograma is not None and al_fotograma(captura, resultado) is False:
                break
    except KeyboardInterrupt:
        pass
    medicion.duracion_s = reloj() - inicio
    return medicion


def p95(valores):
    # Percentil 95 por el método del rango más cercano.

    ordenados = sorted(valores)
    return ordenados[max(0, math.ceil(0.95 * len(ordenados)) - 1)]


def informe(medicion, ventana):
    lineas = []
    n = len(medicion.tiempos_ms)
    if n == 0:
        return "No se ha procesado ningún fotograma."

    fps = n / medicion.duracion_s if medicion.duracion_s > 0 else 0.0
    media = statistics.fmean(medicion.tiempos_ms)
    capacidad = 1000.0 / p95(medicion.tiempos_ms)
    lineas += [
        f"Fotogramas procesados: {n} en {medicion.duracion_s:.1f} s",
        f"  en pino: {medicion.en_pino} ({100.0 * medicion.en_pino / n:.0f} %), "
        f"de ellos con algún error: {medicion.con_error}",
    ]
    if medicion.puntuaciones:
        lineas.append(f"  puntuación media en pino: {statistics.fmean(medicion.puntuaciones):.1f}")
    if medicion.en_pino == 0:
        lineas.append(
            "  El sistema no ha detectado ningún pino: compruebe que el cuerpo entero se ve, "
            "que la imagen no está girada y que el pino está cerca de la vertical."
        )
    lineas += [
        "",
        "(al menos 15 fps)",
        f"  fps efectivos: {fps:.1f}",
        f"  tiempo por fotograma: media {media:.1f} ms, p95 {p95(medicion.tiempos_ms):.1f} ms, "
        f"máximo {max(medicion.tiempos_ms):.1f} ms",
        f"  capacidad con el p95: {capacidad:.1f} fps",
        f"  {'CUMPLE' if fps >= FPS_MINIMO else 'NO CUMPLE'}",
        "",
        "(aviso en 100 ms como máximo)",
    ]
    if medicion.avisos_ms:
        a = medicion.avisos_ms
        lineas += [
            f"  avisos: {len(a)}",
            *(f"    {veces} × {texto}" for texto, veces in medicion.mensajes.most_common()),
            f"  desde el fotograma hasta que empieza a sonar: media {statistics.fmean(a):.1f} ms, "
            f"p95 {p95(a):.1f} ms, máximo {max(a):.1f} ms",
            f"  {'CUMPLE' if max(a) <= LATENCIA_MAXIMA_MS else 'NO CUMPLE'}",
        ]
    else:
        lineas.append("  no se ha emitido ningún aviso")
    lineas += [
        "",
        "(confirmación en 3 fotogramas como máximo)",
        f"  ventana configurada: {ventana} fotogramas, unos {ventana * 1000.0 / fps:.0f} ms a {fps:.1f} fps",
        f"  {'CUMPLE' if ventana <= VENTANA_MAXIMA else 'NO CUMPLE'}",
    ]
    return "\n".join(lineas)


def _argumentos(argv):
    parser = argparse.ArgumentParser(description="Mide el rendimiento en tiempo real del sistema.")
    fuente = parser.add_mutually_exclusive_group(required=True)
    fuente.add_argument("--camara", type=int, metavar="N", help="índice de la cámara")
    fuente.add_argument("--video", type=Path, nargs="+", help="uno o varios vídeos de pinos")
    parser.add_argument("--vista", choices=("lateral", "frontal"), default="lateral")
    parser.add_argument("--segundos", type=float, default=60.0, help="duración con la cámara")
    parser.add_argument("--repetir", type=int, default=1, help="veces que se reproducen los vídeos")
    parser.add_argument("--sin-vista-previa", action="store_true")
    return parser.parse_args(argv)


def main(argv):
    args = _argumentos(argv)

    from core.vision.camera_capture import CameraCapture
    from core.vision.pose_detector import PoseDetector
    from ui.context import find_model

    modelo = find_model()
    if modelo is None:
        print("Falta el modelo de estimación de pose. Ejecute scripts/download_model.py.")
        return 1

    vista = ViewMode.LATERAL if args.vista == "lateral" else ViewMode.FRONTAL
    umbrales = load_thresholds()
    catalogo = load_catalog()
    reproductor = AudioPlayer()
    reproductor.initialize(catalogo.audio_filenames)
    # Se anota ahora: al cerrar el reproductor deja de estar disponible.
    con_audio = reproductor.is_available
    if not con_audio:
        print("Aviso: no hay dispositivo de audio; no se medirán los avisos.")
    motor = FeedbackEngine(catalogo, reproductor, umbrales.feedback)
    servicio = SessionService(
        HandstandAnalyzer.from_thresholds(umbrales, vista), motor, None,
        view_mode=vista, thresholds_applied=ThresholdsApplied.GENERIC, user_id=0,
    )
    if args.camara is not None:
        fuente = CameraCapture(args.camara)
        segundos = args.segundos
    else:
        fuente = VideosEncadenados(args.video, args.repetir)
        segundos = None
    detector = PoseDetector(modelo)

    al_fotograma = None
    if not args.sin_vista_previa:
        import cv2

        from ui.skeleton import overlay

        def al_fotograma(captura, resultado):
            imagen = overlay(
                captura.image, resultado.landmark_result,
                resultado.analysis.alignment_score, mirrored=args.camara is not None,
            )
            cv2.imshow("Medicion (q para terminar)", imagen)
            return (cv2.waitKey(1) & 0xFF) != ord("q")

    fuente.open()
    detector.initialize()
    if segundos is not None:
        print(f"Midiendo durante {segundos:.0f} s. Pulse q o Ctrl+C para terminar antes.")
    else:
        print(f"Midiendo sobre {len(args.video)} vídeo(s), {args.repetir} vez/veces. "
              "Pulse q o Ctrl+C para terminar antes.")
    try:
        medicion = medir(fuente, detector, servicio, segundos=segundos, al_fotograma=al_fotograma)
    finally:
        fuente.close()
        detector.close()
        reproductor.close()
        if al_fotograma is not None:
            cv2.destroyAllWindows()

    if not con_audio:
        medicion.avisos_ms.clear()  # sin audio no hay locución cuyo inicio medir
    print()
    print(informe(medicion, umbrales.feedback.confirmation_frames))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))