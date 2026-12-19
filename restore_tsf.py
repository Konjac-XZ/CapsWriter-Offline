"""Register the two already-signed binaries using the original verification and rollback."""
import sys, hashlib, shutil
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent / 'native/tsf_speech_tip'))
import manage_registration as m

def main():
    m.require_elevated()
    previous=m.registration_states()
    if any(s.registered_path is not None for s in previous):
        raise SystemExit("Existing TSF registration. Inspect status before proceeding.")
    deployed=m.deployment_paths(m.deployment_id())
    for arch in m.architectures():
        dest=deployed[arch.name]
        dest.parent.mkdir(exist_ok=False,parents=True)
        shutil.copy2(arch.build_dll,dest)
        if dest.read_bytes()!=arch.build_dll.read_bytes():
            raise SystemExit("DLL verification failed")
    try:
        for arch in m.architectures():
            m.run_command(m.regsvr32_command(arch,deployed[arch.name]))
        m.verify_registered(deployed)
    except Exception:
        m.rollback_install(previous,deployed)
        raise
    print('TSF x64 and x86 verified')
if __name__=='__main__':
    main()
