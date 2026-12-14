SUMMARY = "GNSS ArraySim finite BRAM capture tools"
LICENSE = "CLOSED"
SRC_URI = "file://capture_tone.py file://capture_gaussian.py file://capture_prn.py file://capture_beam.py file://arraygen_reference.py file://beam_config.example.json file://chips-example.csv file://gnss-check"
S = "${WORKDIR}"
RDEPENDS:${PN} = "python3-core python3-modules libiio-tests"
do_install() {
    install -d ${D}/opt/gnss-arraysim ${D}${bindir}
    install -m 0755 ${WORKDIR}/capture_*.py ${D}/opt/gnss-arraysim/
    install -m 0644 ${WORKDIR}/arraygen_reference.py ${WORKDIR}/beam_config.example.json ${D}/opt/gnss-arraysim/
    install -m 0644 ${WORKDIR}/chips-example.csv ${D}/opt/gnss-arraysim/
    install -m 0755 ${WORKDIR}/gnss-check ${D}${bindir}/gnss-check
}
FILES:${PN} += "/opt/gnss-arraysim"
