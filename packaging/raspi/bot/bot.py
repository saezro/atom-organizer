import requests
import time
import shutil
import os
import subprocess

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]  # EnvironmentFile /etc/telegram-bot.env
INTERVALO = 2
pending_reboot = {}

def enviar_telegram(chatID, mensaje):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    data = {"chat_id": chatID, "text": mensaje}
    try:
        requests.post(url, data=data, timeout=10)
    except:
        print("Error enviando Telegram (¿Sin internet?)")

def obtener_temperatura():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as archivo:
            temperatura = int(archivo.read().strip()) / 1000
        return temperatura
    except Exception as e:
        return None

def obtener_porcentaje():
    try:
        with open("/home/pi/logs/upload_last.txt", "r") as f:
            lines = f.readlines()
            for line in reversed(lines):
                if "Transferred:" in line:
                    return line.strip()
    except:
        return None
    return None

def obtener_almacenamiento():
    dispositivos = []
    path = "/media/pi"
    mensaje = "Estado de almacenamiento: \n"

    if os.path.exists(path):
        for disp in os.listdir(path):
            path_disp = os.path.join(path, disp)
            if os.path.isdir(path_disp):
                dispositivos.append((disp, path_disp))

    for disp, path_disp in dispositivos:
        try:
            total, usado, libre = shutil.disk_usage(path_disp)

            totalgb = total / (1024 ** 3)
            usadogb = usado / (1024 ** 3)
            libregb = libre / (1024 ** 3)

            mensaje += f"Dispositivo {disp}\n"
            mensaje += f"Tamaño: {totalgb:.1f} GB\n"
            mensaje += f"Usado: {usadogb:.1f} GB\n"
            mensaje += f"Libre: {libregb:.1f} GB\n"
            mensaje += "\n"
        except Exception:
            continue

    return mensaje

def reiniciar():
    try:
        subprocess.run(["sudo", "/sbin/reboot"], check=True)
    except Exception as e:
        print("Error al reiniciar")

def comprobar_internet():
    try:
        resultado = subprocess.run(["ping", "-c", "3", "-W", "3", "8.8.8.8"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True )

        if resultado.returncode != 0:
            return "Sin conexión"
        
        # calcular tiempo medio ultima linea
        # rtt min/avg/max/mdev = 8.392/35.438/85.614/35.515 ms

        lineas = resultado.stdout.splitlines()

        for linea in lineas:
            if "rtt" in linea or "round-trip" in linea:
                # segunda parte divido
                part = linea.split("=")[1].strip().split("/")
                promedio = float(part[1])

                if promedio < 50:
                    calidad = "Excelente"
                elif promedio < 150:
                    calidad = "Bueno"
                else:
                    calidad = "Lenta"

                return f"Estado de internet: \n Calidad: {calidad} \n Latencia media: {promedio:.1f} ms"
    except Exception as e:
        return f"No se puede comprobar {e}"

def apagar():
    try:
        subprocess.run(["sudo", "/sbin/shutdown"], check=True)
    except Exception as e:
        print("Error al apagar")

def procesar_mensaje(chatID, texto):
    # todo minuscula y junto
    texto = texto.strip().lower()

    if chatID in pending_reboot:
        if texto in ("si", "sí"):
            pending_reboot.pop(chatID, None)
            mensaje = "🔃 Reiniciadno la Raspberry Pi 🔃"
            enviar_telegram(chatID, mensaje)
            time.sleep(1)
            reiniciar()
            return

        pending_reboot.pop(chatID, None)
        enviar_telegram(chatID, "❌ No se pudo apagar el dispositivo")
        return

    # temp actual de la raspberry pi
    if texto == "/temperatura":
        temperatura = obtener_temperatura()
        if temperatura is None:
            enviar_telegram(chatID,"❌ Error al leer temperatura ❌")
            return

        mensaje = (f" Temperatura de la Raspberry Pi: "f"{temperatura:.1f} °C")
        enviar_telegram(chatID, mensaje)

    # porcentaje de subida al drive
    elif texto == "/drive":
        porcentaje = obtener_porcentaje()
        if porcentaje is None:
            enviar_telegram(chatID,"❌ Error al leer porcentaje ❌")
            return
        mensaje = (f" La subida va por un {porcentaje}")
        enviar_telegram(chatID, mensaje)

    # tamaño, libre y usado de almacenamiento conectado
    elif texto == "/almacenamiento":
        mensaje = obtener_almacenamiento()
        enviar_telegram(chatID, mensaje)

    # reinicia la placa
    elif texto == "/reboot":
        pending_reboot[chatID] = True
        mensaje = "¿Estás seguro que quieres reiniciar el Dispositivo?\nSI o NO"
        enviar_telegram(chatID, mensaje)

    # comprueba si la conexión es buena o no
    elif texto == "/internet":
        mensaje = "🌐 Comprobando conexión... \n Un momento"
        enviar_telegram(chatID, mensaje)
        mensaje = comprobar_internet()
        enviar_telegram(chatID, mensaje)
    
    elif texto == "/start":
        mensaje = "Estas son las funciones que puedo realizar: \n /temperatura\n/drive\n/almacenamiento\n/internet\n/reboot"
        enviar_telegram(chatID, mensaje)
    else:
        enviar_telegram(chatID,"? Comando desconocido ?")

def obtener_mensajes(offset=None):

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
    params = {"timeout": 1}

    if offset is not None:
        params["offset"] = offset

    try:
        respuesta = requests.get(url,params=params,timeout=35)
        respuesta.raise_for_status()
        datos = respuesta.json()

        if not datos.get("ok"):
            return []

        return datos.get("result", [])

    except requests.RequestException as e:
        return []

def main():
    offset = None

    mensajes_antiguos = obtener_mensajes(offset)
    if mensajes_antiguos:
        offset = mensajes_antiguos[-1]["update_id"] + 1

    while True:
        try:
            mensajes = obtener_mensajes(offset)
            for mensaje in mensajes:
                offset = mensaje["update_id"] + 1
                if "message" not in mensaje:
                    continue
                datos_mensaje = mensaje["message"]

                if "text" not in datos_mensaje:
                    continue

                chatID = datos_mensaje["chat"]["id"]
                texto = datos_mensaje["text"]
                procesar_mensaje(chatID, texto)

        except KeyboardInterrupt:
            break
        time.sleep(INTERVALO)

if __name__ == "__main__":
    main()
