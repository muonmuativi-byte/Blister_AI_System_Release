"""Official Vision launcher for the UI or explicitly confirmed BASLER LIVE."""
import argparse
from core.launcher_identity import run_with_process_identity
from vision.standalone import main as gui_main, run_headless_basler_live, run_headless_replay


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--headless', action='store_true')
    parser.add_argument('--gui-auto-live', action='store_true')
    parser.add_argument('--basler-live', action='store_true')
    parser.add_argument('--replay', action='store_true')
    parser.add_argument('--camera-released-confirmed', action='store_true')
    parser.add_argument('--start-hidden', action='store_true')
    parser.add_argument('--launcher-show-file')
    parser.add_argument('--launcher-stop-file')
    parser.add_argument('--launcher-identity-file')
    parser.add_argument('--launcher-identity-token')
    parser.add_argument('--launcher-session-id')
    args = parser.parse_args(argv)
    identity_values = (args.launcher_identity_file, args.launcher_identity_token,
                       args.launcher_session_id)
    if any(identity_values) and not all(identity_values):
        parser.error('launcher process identity requires file, token and session id together')
    if args.headless and args.gui_auto_live:
        parser.error('choose either headless or GUI auto-live, not both')
    if args.replay and args.basler_live:
        parser.error('choose either --replay or --basler-live, not both')
    live_mode = args.headless or args.gui_auto_live
    if not args.replay and any((live_mode, args.basler_live, args.camera_released_confirmed)) and not all(
            (live_mode, args.basler_live, args.camera_released_confirmed)):
        parser.error('automatic BASLER LIVE requires a mode plus both explicit live confirmation flags')
    def operation():
        if args.replay:
            if args.headless:
                return run_headless_replay(stop_request_path=args.launcher_stop_file)
            elif args.gui_auto_live:
                return gui_main(auto_start_replay=True, stop_request_path=args.launcher_stop_file,
                                start_hidden=args.start_hidden, show_request_path=args.launcher_show_file)
            return gui_main(auto_start_replay=True, stop_request_path=args.launcher_stop_file,
                            start_hidden=args.start_hidden, show_request_path=args.launcher_show_file)
        if args.headless:
            return run_headless_basler_live(stop_request_path=args.launcher_stop_file)
        elif args.gui_auto_live:
            if args.start_hidden or args.launcher_show_file:
                return gui_main(auto_start_live=True, stop_request_path=args.launcher_stop_file,
                                start_hidden=args.start_hidden, show_request_path=args.launcher_show_file)
            return gui_main(auto_start_live=True, stop_request_path=args.launcher_stop_file)
        return gui_main()
    return run_with_process_identity(operation, path=args.launcher_identity_file,
        token=args.launcher_identity_token, session_id=args.launcher_session_id)


if __name__ == "__main__":
    raise SystemExit(main())
