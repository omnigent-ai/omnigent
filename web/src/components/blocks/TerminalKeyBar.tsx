// Keys a phone's on-screen keyboard lacks, shown under a terminal on touch clients.

import { ArrowDownIcon, ArrowLeftIcon, ArrowRightIcon, ArrowUpIcon } from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import type { TerminalTouchKey } from "./TerminalSession";

const ARROW_KEYS: readonly { key: TerminalTouchKey; label: string; icon: ReactNode }[] = [
  { key: "left", label: "Left", icon: <ArrowLeftIcon aria-hidden="true" /> },
  { key: "up", label: "Up", icon: <ArrowUpIcon aria-hidden="true" /> },
  { key: "down", label: "Down", icon: <ArrowDownIcon aria-hidden="true" /> },
  { key: "right", label: "Right", icon: <ArrowRightIcon aria-hidden="true" /> },
];

interface TerminalKeyBarProps {
  /** The terminal's background, so the bar reads as part of it. */
  backgroundColor: string;
  /** False while the terminal can't take input. */
  enabled: boolean;
  /** Send one key to the terminal. */
  onKey: (key: TerminalTouchKey) => void;
  /** Arm Ctrl for the next typed character, calling *onUsed* once it applies; null disarms. */
  onArmCtrl: (onUsed: (() => void) | null) => void;
}

/**
 * Esc, Tab, a one-shot Ctrl and the arrow keys. Ctrl applies to the next
 * character typed on the keyboard, so Ctrl then B sends Ctrl+B.
 */
export function TerminalKeyBar({
  backgroundColor,
  enabled,
  onKey,
  onArmCtrl,
}: TerminalKeyBarProps) {
  const [ctrlArmed, setCtrlArmed] = useState(false);
  // Once the bar is gone nothing shows Ctrl as armed, so don't leave it armed.
  useEffect(() => () => onArmCtrl(null), [onArmCtrl]);
  const toggleCtrl = () => {
    const arm = !ctrlArmed;
    setCtrlArmed(arm);
    onArmCtrl(arm ? () => setCtrlArmed(false) : null);
  };
  const sendKey = (key: TerminalTouchKey) => {
    setCtrlArmed(false);
    onKey(key);
  };
  return (
    <div
      role="toolbar"
      aria-label="Terminal keys"
      data-testid="terminal-key-bar"
      className="flex shrink-0 items-center gap-1 overflow-x-auto px-3 pb-2"
      style={{ backgroundColor }}
    >
      <TerminalKeyButton label="Esc" enabled={enabled} onPress={() => sendKey("escape")}>
        Esc
      </TerminalKeyButton>
      <TerminalKeyButton label="Tab" enabled={enabled} onPress={() => sendKey("tab")}>
        Tab
      </TerminalKeyButton>
      <TerminalKeyButton label="Ctrl" enabled={enabled} pressed={ctrlArmed} onPress={toggleCtrl}>
        Ctrl
      </TerminalKeyButton>
      {ARROW_KEYS.map(({ key, label, icon }) => (
        <TerminalKeyButton key={key} label={label} enabled={enabled} onPress={() => sendKey(key)}>
          {icon}
        </TerminalKeyButton>
      ))}
    </div>
  );
}

function TerminalKeyButton({
  label,
  enabled,
  pressed,
  onPress,
  children,
}: {
  label: string;
  enabled: boolean;
  /** Set for a toggle key, so assistive tech announces its state. */
  pressed?: boolean;
  onPress: () => void;
  children: ReactNode;
}) {
  return (
    <Button
      type="button"
      variant={pressed ? "default" : "secondary"}
      size="sm"
      className="h-9 min-w-11 font-mono"
      aria-label={label}
      aria-pressed={pressed}
      disabled={!enabled}
      // Keep focus, and with it the on-screen keyboard, where it is.
      onPointerDown={(event) => event.preventDefault()}
      onClick={onPress}
    >
      {children}
    </Button>
  );
}
