"""Restore both TSF views using the verified Release installation workflow."""

from native.tsf_speech_tip import manage_registration as registration


def main() -> None:
    registration.require_supported_host()
    registration.install(skip_build=True, dry_run=False, require_empty=True)


if __name__ == "__main__":
    main()
