"""Lab addresses. Copy this file to lab_settings.py (not in git) and put your lab's addresses there; without it these
placeholders are used."""
RF_COMPUTER = "192.168.1.20"  # the RF computer (runs rf/tcp_run_power_profile.py); the NMR client sends to it
MXG_ADDRESS = "TCPIP0::192.168.1.30::inst0::INSTR"  # the MXG signal generator (VISA address)
SCOPE_ADDRESS = "TCPIP::192.168.1.40::INSTR"  # the oscilloscope, for rf/tools/scope_read.py
ALLOWED = ("192.168.1.", "127.0.0.1")  # address starts the RF server answers: the lab network, and itself (tests)
