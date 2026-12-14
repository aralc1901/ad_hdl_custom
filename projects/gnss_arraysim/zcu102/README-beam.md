# Captura y test de generadores con ArrayGen

Este flujo prueba, en este orden, `tone+arraygen`, `gaussian+arraygen`,
`prn+arraygen` y la suma de las tres ramas. El control y el modelo de referencia
están en `capture_beam.py`. Se pueden ejecutar por separado con `--mode tone`,
`gaussian`, `prn` o `all`; `--mode suite` ejecuta las cuatro pruebas y se detiene
si alguna falla.

```text
tone     -> adaptación I/Q -> ArrayGen T -> FIFO T --+
gaussian -> adaptación I/Q -> ArrayGen G -> FIFO G --+-> suma CH0..CH3 -> snapshot
prn      -> adaptación I/Q -> ArrayGen P -> FIFO P --+                  -> BRAM -> CSV
```

Cada salida de antena es **compleja**: I y Q de 16 bits. Un snapshot contiene
cuatro parejas I/Q (128 bits). Se suma CH0 con CH0, CH1 con CH1, etc., por
separado para I y Q. Se suman con 18 bits y se saturan a [-32768,32767], sin
dividir entre tres. La máscara de fuentes permite comprobar cada rama usando
el mismo camino de captura; las otras aportan cero.

Las FIFO de 16 snapshots absorben las distintas latencias. La suma consume
una muestra de cada rama habilitada sólo cuando todas tienen datos y la
captura acepta el resultado. Una FIFO llena frena su ArrayGen y éste frena su
generador. Se alinean **índices de muestras**, no ciclos de reloj: el inicio
secuencial por AXI del PS no representa un desfase de señal. Las frecuencias
se definen por el reloj de muestras lógico configurado en los generadores;
este camino de prueba no impone una cadencia de salida de 4 Msps ni transmite
por RF.

## Parámetros y formatos

Copiar `beam_config.example.json` y editarlo para la prueba. Cada fuente tiene
`azimuth_deg` y `elevation_deg` propios. `carrier_hz` y `positions_m` son
comunes. Por defecto se usa GPS L1 (1575,42 MHz) y la geometría del C++
`tb_jam_gen.cc`, en orden CH0..CH3:

```text
(+0.0476,+0.0476,0), (+0.0476,-0.0476,0),
(-0.0476,-0.0476,0), (-0.0476,+0.0476,0) metros
```

La convención es azimut desde +Y hacia +X, elevación sobre XY y
`w[a] = exp(+j*2*pi*fc/c * dot(pos[a], [cos(el)*sin(az), cos(el)*cos(az), sin(el)]))`.
Son pesos de generación de un frente de onda. Se cuantizan con suelo a Q6.10
y se escriben por AXI-Lite (`mode=0`, `output_scale=1`).

Las salidas de los generadores son Q2.14 de 16 bits. El adaptador toma los
bits 15:4 de I y de Q: `x_adc = raw >> 4`, con signo, sin reordenar I/Q. Así,
amplitud normalizada 1 se convierte en 1024 cuentas de entrada ArrayGen. Se
pierden cuatro bits fraccionarios; no se deben conectar directamente los
24 bits bajos del bus original. El modelo Python incluye esta adaptación,
los pesos cuantizados, el redondeo de salida del core y la saturación de suma.

El ejemplo PRN contiene **siete chips de prueba**, no un código GPS real.
Sustituir `prn.chips` por las parejas I/Q int8 deseadas (1..4096 chips).
El PRN no tiene registro de amplitud; se controla con los valores de chips.
Para el ruido se recomienda empezar con amplitudes pequeñas. El comparador
rechaza señales ideales próximas al desbordamiento Q2.14 para evitar que un
pequeño error numérico cambie el signo por wrap y enmascare la prueba.

## Ejecutar en placa

Se necesita un **bitstream y XSA nuevos de esta revisión**, Linux con acceso
al mapa PL y `/dev/mem`, y las IP sin otra aplicación que las controle. El
bitstream anterior no contiene estas conexiones. La preparación PetaLinux
incluye ahora el script, sus modelos y el JSON; el validador XSA exige las
direcciones nuevas y el device tree mantiene sus nodos disponibles para MMIO.

Después de cargar/resetear PL, desde `zcu102/` en la placa, o desde
`/opt/gnss-arraysim/` con la imagen preparada:

```bash
sudo python3 capture_beam.py --config beam_config.example.json \
  --mode suite --samples 1024 --output /tmp/beam
```

Se generan `beam.tone.csv`, `beam.gaussian.csv`, `beam.prn.csv` y `beam.all.csv`.
Cada captura tiene además `.comparison.csv` y `.json`. El CSV medido se guarda
antes del veredicto; un fallo devuelve código 1. Se comprueba cada componente
por muestra y antena. El límite inicial es 6 cuentas por rama (18 en `all`),
configurable con `--tolerance-lsb`. Es un criterio de integración nuevo que
cubre la cuantización de generador, adaptación y ArrayGen; no es una
verificación bit a bit del generador ni una especificación de calidad de beam.

El JSON conserva parámetros originales, pesos programados y estados para la
siguiente adquisición. `phase_start=0` del tono y los estados iniciales PRN
del ejemplo sólo son correctos tras reset PL. La suite propaga los estados
entre pruebas automáticamente. Para ejecutar las pruebas individualmente,
sin reset entre ellas:

```bash
sudo python3 capture_beam.py --config beam_config.example.json \
  --mode tone --samples 1024 --output /tmp/tone_beam.csv
sudo python3 capture_beam.py --config /tmp/tone_beam.csv.json --continue \
  --mode gaussian --samples 1024 --output /tmp/gaussian_beam.csv
sudo python3 capture_beam.py --config /tmp/gaussian_beam.csv.json --continue \
  --mode prn --samples 1024 --output /tmp/prn_beam.csv
sudo python3 capture_beam.py --config /tmp/prn_beam.csv.json --continue \
  --mode all --samples 1024 --output /tmp/all_beam.csv
```

`--continue` usa `next_configuration`. Sin esta opción, un JSON de captura
reproduce la configuración original para analizar su CSV. No ejecutar la
suite con estados cero después de otros tests de generadores sin reset PL.
Tras un timeout, resetear/recargar PL antes de repetir: podría quedar una
ráfaga incompleta y se desconoce el estado alcanzado.

El control resetea sólo los ArrayGen, las FIFO y el capturador entre pruebas;
no resetea los generadores. Libera ese reset antes de acceder a los registros
AXI-Lite de ArrayGen, arma la captura y arranca los consumidores antes de los
productores. Tras terminar restaura el camino de las capturas individuales
anteriores (`capture_tone.py`, etc.). No ejecutar capturas simultáneas desde
otros procesos.

## Comparar en el PC sin placa

Copiar el CSV y su JSON, y ejecutar con el mismo modo y número de muestras:

```bash
python3 capture_beam.py --config /tmp/all_beam.csv.json \
  --mode all --samples 1024 --input-csv /tmp/all_beam.csv \
  --output /tmp/all_recheck
```

Contrato CSV: `sample,word_hex,ch0_i_raw,ch0_q_raw,...,ch3_i_raw,ch3_q_raw`.
En `word_hex` (128 bits), los bits bajos contienen CH0 I, después CH0 Q,
CH1 I, CH1 Q, etc. Todos son enteros con signo de 16 bits en cuentas DAC.
Se verifican índices consecutivos desde cero, cantidad, ancho y coherencia
entre la palabra empaquetada y las columnas. La comparación tiene una fila
por muestra, antena y componente: medida, referencia, error y tolerancia.

## Simulación y comprobaciones del host

El exportador ejecuta los **tops HLS originales** de los tres generadores y
`fp_arraygen_loop`, con la adaptación y suma de esta integración. Compila un
harness en un directorio temporal, no modifica las fuentes externas y guarda
sus hashes, logs y los cuatro CSV. Requiere Vitis HLS 2022.2:

```bash
python3 export_beam_csim.py --config beam_config.example.json \
  --source-dir /home/clara/fpga/git/gnss_arraysim_hdl/ip_cores \
  --output-dir /tmp/beam_csim
```

El exportador requiere las tres fuentes en el JSON incluso al elegir un modo
individual. Su proceso empieza con acumuladores estáticos reiniciados: exige
fase de tono cero y semilla Gaussian no nula. La suite C++ conserva estados
entre las cuatro pruebas. Sus streams C++ no modelan tiempos ni contrapresión;
se comprueban por separado en RTL:

```bash
# Desde la raíz del repositorio:
python3 -m unittest discover -s projects/gnss_arraysim/zcu102 -p 'test_capture*.py' -v
# En un directorio temporal, con el bin/ de Vivado en PATH:
xvlog --sv /ruta/ad_hdl_custom/projects/gnss_arraysim/zcu102/{beam_input.v,beam_sum.v,stream_capture.v,tb_beam_sum.sv}
xelab tb_beam_sum -s beam_tb
xsim beam_tb -runall
```

La compilación habitual sólo valida BD. Para generar el bitstream/XSA,
seguir el flujo completo documentado en el README del proyecto con
`GNSS_FULL_BUILD=1`, y comprobar recursos y timing antes de cargarlo.

Validación del 14-12-2026: 46 tests Python pasan; simulación RTL XSim pasa
(conversión, máscaras, alineación con productores a distinta velocidad, FIFO
llena, contrapresión, wrap de punteros, reset, saturación positiva/negativa y
captura finita). Simulación C++: 1024 snapshots por modo, errores máximos
T=1, G=0, P=0 y suma=0 cuentas frente al modelo Python. Vivado 2022.2 valida
el BD conectado; persisten avisos del diseño base y del Tcl Store local,
sin avisos críticos de ancho en las conexiones nuevas. **No se ha ejecutado
síntesis, implementación, bitstream ni adquisición de esta revisión en placa.**

## Mapa PS y control

| Bloque | Dirección PS | Rango |
| --- | --- | --- |
| ArrayGen tono (`fp_arraygen_0`) | `0x87090000` | 64 KiB |
| ArrayGen Gaussian | `0x870a0000` | 64 KiB |
| ArrayGen PRN | `0x870b0000` | 64 KiB |
| GPIO beam | `0x870c0000` | 4 KiB |
| BRAM snapshots CH0 | `0x870d0000` | 4 KiB |
| BRAM snapshots CH1 | `0x870e0000` | 4 KiB |
| BRAM snapshots CH2 | `0x870f0000` | 4 KiB |
| BRAM snapshots CH3 | `0x87100000` | 4 KiB |

Los generadores conservan sus direcciones originales. Las cuatro BRAM de
32 bits se escriben **en el mismo flanco**, con contador y enable comunes;
CHa guarda `{Q,I}` en `base[a]+4*n`. Admiten 1..1024 snapshots completos por
adquisición. Este reparto evita las restricciones de anchos iguales A/B del
modo AXI BRAM Controller. Todo usa `sys_cpu_clk` a 100 MHz.

GPIO canal 1 (`DATA=0`, `TRI=4`): ARM bit0, PAUSE bit1, ruta beam bit2,
reset beam activo alto bit3, máscara tono/Gaussian/PRN bits4/5/6,
RUN ArrayGen bit7, longitud bits26:16. Cambiar ruta/máscara sólo con los
generadores inactivos y resetear las ramas antes de otra captura. Canal 2
(`DATA=8`, `TRI=12`) conserva el estado de `stream_capture`: contador10:0,
DONE11, BUSY12, longitud inválida13, rearme durante BUSY14, READY15.

ArrayGen usa los registros originales: `mode=0x10`, `output_scale=0x18`,
`w1..w4=0x20,0x2c,0x38,0x44` (float real seguido de float imaginario).
`ap_start` es un pin controlado por GPIO RUN y máscara; no hay AP_CTRL AXI.
`ap_continue=1` y la FIFO de pesos realtime permanece vacía.
