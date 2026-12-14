SUMMARY = "GNSS ArraySim ZCU102 on-board hardware tests"
LICENSE = "CLOSED"
SRC_URI = "file://capture_tone.py file://capture_gaussian.py file://capture_prn.py file://capture_beam.py file://arraygen_reference.py file://beam_config.example.json file://run_hw_tests.py"
S = "${WORKDIR}"
inherit allarch
RDEPENDS:${PN} = "python3-core python3-modules"

do_install() {
    install -d ${D}${bindir}/gnss-hw-tests
    for script in capture_tone.py capture_gaussian.py capture_prn.py capture_beam.py arraygen_reference.py run_hw_tests.py; do
        install -m 0755 ${WORKDIR}/$script ${D}${bindir}/gnss-hw-tests/$script
    done
    install -m 0644 ${WORKDIR}/beam_config.example.json ${D}${bindir}/gnss-hw-tests/
}

FILES:${PN} = "${bindir}/gnss-hw-tests"
