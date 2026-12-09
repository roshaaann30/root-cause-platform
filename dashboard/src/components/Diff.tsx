export function DiffView({ diff }: { diff: string }) {
  const lines = diff.replace(/\n$/, "").split("\n");
  let oldNo = 0;
  let newNo = 0;
  return (
    <div className="scroll-thin overflow-x-auto rounded border border-line bg-surface">
      {lines.map((line, i) => {
        const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)/.exec(line);
        if (hunk) {
          oldNo = Number(hunk[1]);
          newNo = Number(hunk[2]);
          return <div key={i} className="diff-line bg-signal-soft text-signal">{line}</div>;
        }
        if (/^(diff --git|index |--- |\+\+\+ )/.test(line)) {
          return <div key={i} className="diff-line bg-paper text-ink-3">{line}</div>;
        }
        let cls = "";
        let a: number | string = "";
        let b: number | string = "";
        if (line.startsWith("+")) {
          cls = "bg-ok-soft text-[#165c3e]";
          b = newNo++;
        } else if (line.startsWith("-")) {
          cls = "bg-fault-soft text-[#9b2c1b]";
          a = oldNo++;
        } else {
          a = oldNo++;
          b = newNo++;
        }
        return (
          <div key={i} className={`flex ${cls}`}>
            <span className="w-10 shrink-0 select-none pr-2 text-right font-mono text-[11px] leading-[1.65] text-ink-3">{a}</span>
            <span className="w-10 shrink-0 select-none pr-2 text-right font-mono text-[11px] leading-[1.65] text-ink-3">{b}</span>
            <span className="diff-line pl-1">{line}</span>
          </div>
        );
      })}
    </div>
  );
}
