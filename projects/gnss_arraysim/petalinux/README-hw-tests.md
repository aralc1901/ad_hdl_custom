El runner de esta página conserva los tests individuales de generadores.
El datapath ArrayGen se prueba con `capture_beam.py --mode suite`, después de
reset PL, siguiendo [README-beam.md](../zcu102/README-beam.md).

# PetaLinux 2022.2 y pruebas GNSS ArraySim/ZCU102

Estos scripts preparan el software para un **XSA y bitstream ya compilados con
Vivado 2022.2**. No compilan HDL ni modifican la tarjeta SD. PetaLinux debe
estar cargado en el shell (`source <instalación>/settings.sh`). La BootROM es
interna al ZynqMP; `BOOT.BIN` agrupa FSBL, PMUFW, TF-A, U-Boot y el bitstream.

## Secuencia en el host

Trabajar en un disco local con espacio para Yocto. Elegir una ruta de proyecto
fuera del repositorio HDL; el directorio generado y `images/linux` no se
versionan. Ejemplo:

```bash
source /ruta/a/petalinux/2022.2/settings.sh
cd /home/clara/fpga/git/ad_hdl_custom
scripts=projects/gnss_arraysim/petalinux
xsa=/ruta/al/system_top.xsa
bit=/ruta/al/system_top.bit
plnx=/ruta/de/trabajo/gnss_arraysim_zcu102_petalinux

bash "$scripts/setup.sh" "$xsa" "$plnx"
# Revisar placa ZCU102, consola, arranque SD, tipo de rootfs y device tree.
# La configuración debe ofrecer Python 3 y acceso MMIO a /dev/mem.
bash "$scripts/build_images.sh" "$plnx" "$bit"
bash "$scripts/stage_sd.sh" "$plnx" /ruta/de/staging-sd
```

`setup.sh` crea un proyecto `zynqMP` si falta, importa el XSA, copia los tres
programas de captura y `run_hw_tests.py` a una receta `gnss-hw-tests` bajo
`project-spec/meta-user/recipes-apps/`, pide Python 3 en
`project-spec/meta-user/conf/user_rootfsconfig` y aplica la configuración
rootfs. Repetir `setup.sh` tras cambiar el XSA o estos scripts. Los cambios
locales del proyecto PetaLinux se conservan, salvo los cuatro archivos de la
receta que se actualizan deliberadamente.

`build_images.sh` exige resultados no vacíos de PetaLinux y empaqueta el
bitstream indicado. `stage_sd.sh` copia `BOOT.BIN`, `image.ub` y `boot.scr` si
existe a un directorio normal, sin formatear ni montar dispositivos. Antes de
copiar a la partición FAT de la SD, confirmar que el modo de arranque y el
tipo de rootfs elegidos corresponden a esos archivos; una configuración con
rootfs ext4 requiere además una partición ext4 preparada. Guardar el hash del
XSA junto al archivo `gnss-images.sha256` generado para asociar Linux al
hardware exacto.

## Prueba en la ZCU102

Con el bitstream correspondiente cargado, consola Linux y `/dev/mem`:

```bash
sudo python3 /usr/bin/gnss-hw-tests/run_hw_tests.py \
  --output-dir /tmp/gnss-results
```

Ejecutar **una vez tras arrancar o reiniciar la PL**: tono y PRN mantienen
estado de fase entre ejecuciones, y sus referencias suponen fase inicial cero.
El ejecutor llama a las capturas de tono, PRN y ruido con timeout; compara el
tono y el PRN con patrones deterministas, mide una propiedad básica del ruido
y deja CSV, logs y `report.json`. Para una repetición sin reset PL se pueden
omitir las referencias de tono/PRN con `--skip-tone --skip-prn`; queda la prueba
de ruido y la lectura de registros ArrayGen. El test gaussiano es sólo un
smoke test: el repositorio HLS original informa fallos de correlación y se
necesitan capturas más largas y análisis independiente para validar estadística.

ArrayGen **no tiene prueba de datos**: el diseño HDL actual mantiene
`ap_start=0` y sus puertos `ap_fifo` estacionados. El ejecutor sólo lee el
registro AXI-Lite `mode` en `0x87090010` e informa `arraygen_datapath: SKIP`.
La prueba funcional requerirá adaptador de 24 bits, arranque `ap_ctrl_chain`,
consumidor de 128 bits y un XSA/bitstream nuevos. Tampoco se prueban aquí RF,
AD9361 ni DMA: sus rutas originales permanecen en el BD.

Requisitos adicionales antes del arranque: revisar el device tree generado
del XSA, el mapa AXI final (`0x87000000`–`0x87100000`), permisos `/dev/mem`,
`CONFIG_DEVMEM` y el tipo de rootfs. Si la política del kernel impide acceso
MMIO, sustituirlo por UIO/driver y adaptar los tres scripts. Verificar la
consola serie, el modo SD y que la SD usada corresponde al mismo XSA/bitstream.

## Estado de verificación

2026-11-16: se han comprobado sintaxis de shell/Python, preparación de la
receta, empaquetado y staging con herramientas simuladas. PetaLinux no está instalado en el entorno
de desarrollo inspeccionado y no hay XSA/bitstream de la revisión de cuatro
IP; **no se han ejecutado** `petalinux-build`, empaquetado real, arranque SD ni
tests de hardware. Las direcciones y protocolos proceden del `system.bd`
validado en Vivado 2022.2. Ningún script hace `git push`.
