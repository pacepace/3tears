import re,sys,collections,math
t=open(sys.argv[1]).read(); b=open(sys.argv[2]).read()
d=collections.defaultdict(dict)
for m in re.finditer(r'cells\.(\w+\.\w+)\.([\w-]+\.\w+)\.accuracy\.(\w+) = ([\d.]+)',t):
    d[m[2]][(m[1],m[3])]=float(m[4])
bal={m[1]:float(m[2]) for m in re.finditer(r'balanced_accuracy\.([\w-]+\.\w+)\.mean = ([\d.]+)',b)}
for a in sorted(d):
    means=[v for (c,s),v in d[a].items() if s=='mean']; hws=[v for (c,s),v in d[a].items() if s=='half_width']
    m=sum(means)/len(means); hw=math.sqrt(sum(h*h for h in hws))/len(hws)
    print(f"{a:16} cellmean={m:6.2f} bal={bal[a]:5.1f} derived_hw={hw:.2f} lo={m-hw:.2f} hi={m+hw:.2f} gap_over_hw={(m-90)/hw:+.1f}")
