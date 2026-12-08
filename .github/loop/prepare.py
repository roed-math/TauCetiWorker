"""Write tests/loop_subject.py for one loop variant: before|after[-widened].

-widened holds every pidfile child for 0.3 s between open() and write(), the window a
descheduled child sits in on a loaded runner.
"""

import sys
from pathlib import Path

variant = sys.argv[1]
side, _, widened = variant.partition("-")
source = (Path(__file__).parent / f"process_cleanup_{side}.py").read_text()

PATCHES = {
    "before": [
        (
            "\"open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(3600)\"",
            "\"f=open(sys.argv[1],'w'); time.sleep(.3); f.write(str(os.getpid())); f.close(); time.sleep(3600)\"",
        ),
        (
            "\"import os,sys; open(sys.argv[1], 'w').write(str(os.getpid()))\"",
            "\"import os,sys,time; f=open(sys.argv[1], 'w'); time.sleep(.3); f.write(str(os.getpid()))\"",
        ),
        (
            "f\"Path({str(self.pidfile)!r}).write_text(str(__import__('os').getpid())); time.sleep(3600)\"",
            "f\"f=open({str(self.pidfile)!r},'w'); time.sleep(.3); f.write(str(__import__('os').getpid())); "
            "f.close(); time.sleep(3600)\"",
        ),
    ],
    "after": [
        (
            "f\"import os; open({partial!r},'w').write(str(os.getpid())); ",
            "f\"import os,time; f=open({partial!r},'w'); time.sleep(.3); f.write(str(os.getpid())); f.close(); ",
        ),
    ],
}

if widened:
    for old, new in PATCHES[side]:
        assert source.count(old) == 1, (variant, old)
        source = source.replace(old, new)
(Path(__file__).parents[2] / "tests/loop_subject.py").write_text(source)
print(f"prepared {variant}")
