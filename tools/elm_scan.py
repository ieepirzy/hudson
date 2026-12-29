"""Read-only OBD scan over ELM327. Sends only services 01 02 03 06 07 09 0A 19 22.

Close hudson first: the adapter can only serve one program at a time.

    python3 tools/elm_scan.py misfire         # per-cylinder misfire counts (seconds)
    python3 tools/elm_scan.py scan            # codes, freeze frame, live values, mode 06
    python3 tools/elm_scan.py live 60 idle    # log live data for 60 s to live-idle.csv
    python3 tools/elm_scan.py uds             # probe other modules (UDS only)
    python3 tools/elm_scan.py selftest        # decoder check, no car needed

"now" misfire counts cover the current engine run and reset on restart.
Output goes to logs/elm_scan/.
"""
import sys,time,re,subprocess,csv,os
PORT='/dev/rfcomm0'; OUT=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),'logs','elm_scan')
OK={'01','02','03','06','07','09','0A','19','22'}

def parse(text):
    """ELM text with ATH1 -> {can_id: [payload bytes,...]}, reassembling ISO-TP."""
    msgs={}; part={}
    for line in text.replace('\r','\n').split('\n'):
        h=line.replace(' ','').strip()
        if not re.fullmatch(r'[0-9A-Fa-f]{5,19}',h) or len(h)%2==0: continue
        cid=h[:3].upper(); b=bytes.fromhex(h[3:]); t=b[0]>>4
        if t==0: msgs.setdefault(cid,[]).append(b[1:1+(b[0]&15)])
        elif t==1: part[cid]=[((b[0]&15)<<8)|b[1],bytearray(b[2:]),1]
        elif t==2 and cid in part:
            p=part[cid]
            if (b[0]&15)!=p[2]&15: del part[cid]; continue
            p[1]+=b[1:]; p[2]+=1
            if len(p[1])>=p[0]: msgs.setdefault(cid,[]).append(bytes(p[1][:p[0]])); del part[cid]
    for cid in part: msgs.setdefault(cid+'_INCOMPLETE',[]).append(bytes(part[cid][1]))
    return msgs

def dtc(a,b): return 'PCBU'[a>>6]+f'{(a>>4)&3}{a&15:X}{b:02X}'
s8=lambda x:x-256 if x>127 else x
s16=lambda x:x-65536 if x>32767 else x
W=lambda d:d[0]*256+d[1]
PID={0x04:('load%',lambda d:d[0]/2.55),0x05:('coolantC',lambda d:d[0]-40),
0x06:('STFT1%',lambda d:d[0]/1.28-100),0x07:('LTFT1%',lambda d:d[0]/1.28-100),
0x08:('STFT2%',lambda d:d[0]/1.28-100),0x09:('LTFT2%',lambda d:d[0]/1.28-100),
0x0A:('fuelkPa_g',lambda d:d[0]*3),0x0B:('MAPkPa',lambda d:d[0]),0x0C:('rpm',lambda d:W(d)/4),0x0D:('kmh',lambda d:d[0]),
0x0E:('timing',lambda d:d[0]/2-64),0x0F:('IATC',lambda d:d[0]-40),0x10:('MAFg/s',lambda d:W(d)/100),0x11:('throttle%',lambda d:d[0]/2.55),
0x15:('O2B1S2_V',lambda d:d[0]/200),0x19:('O2B2S2_V',lambda d:d[0]/200),0x14:('O2B1S1_V',lambda d:d[0]/200),0x18:('O2B2S1_V',lambda d:d[0]/200),
0x1F:('runtime_s',W),0x21:('kmMIL',W),0x23:('railkPa',lambda d:W(d)*10),0x24:('lamB1S1',lambda d:W(d)/32768),0x28:('lamB2S1',lambda d:W(d)/32768),
0x2C:('EGRcmd%',lambda d:d[0]/2.55),0x2E:('purge%',lambda d:d[0]/2.55),0x30:('warmups',lambda d:d[0]),0x31:('kmSinceClear',W),0x33:('baro',lambda d:d[0]),
0x34:('lamB1S1',lambda d:W(d)/32768),0x38:('lamB2S1',lambda d:W(d)/32768),0x3C:('catB1S1C',lambda d:W(d)/10-40),0x3D:('catB2S1C',lambda d:W(d)/10-40),
0x42:('ecuV',lambda d:W(d)/1000),0x43:('absload%',lambda d:W(d)/2.55),0x44:('lamCmd',lambda d:W(d)/32768),0x5C:('oilC',lambda d:d[0]-40)}

class Elm:
    def __init__(s):
        import serial
        r=subprocess.run(['fuser',PORT],capture_output=True,text=True)
        busy=[p for p in r.stdout.split() if 'blueman' not in open(f'/proc/{p}/cmdline').read()]
        if busy: sys.exit(f'port in use by PID {busy}; not opening it')
        os.makedirs(OUT,exist_ok=True); s.s=serial.Serial(PORT,38400,timeout=0.05,exclusive=True); s.log=open(f'{OUT}/raw.log','a')
    def raw(s,cmd,t=6):
        s.s.reset_input_buffer(); s.s.write((cmd+'\r').encode()); buf=b''; e=time.time()+t
        while time.time()<e and b'>' not in buf: buf+=s.s.read(256)
        o=buf.decode('ascii','replace').replace('\0','').replace('>','')
        s.log.write(f'{time.time():.3f} {cmd} -> {o!r}\n'); s.log.flush(); return o
    def q(s,cmd,t=6):
        assert cmd[:2] in OK,cmd
        return parse(s.raw(cmd,t))
    def init(s):
        for c in ('ATZ','ATE0','ATL0','ATS0','ATH1','ATAT1','ATST64','ATSP6'): r=s.raw(c)
        print('adapter',s.raw('ATI').strip(),'| battery',s.raw('ATRV').strip())

def supported(e,mode):
    sup={}
    for base in range(0,0x100,0x20):
        got=False
        for cid,ms in e.q(f'{mode}{base:02X}'+('00' if mode=='02' else '')).items():
            for m in ms:
                k=3 if mode=='02' else 2
                if len(m)>=k+4 and m[0]==int(mode,16)+0x40 and m[1]==base:
                    bits=int.from_bytes(m[k:k+4],'big')
                    ids=[base+i+1 for i in range(32) if bits>>(31-i)&1]
                    sup.setdefault(cid,set()).update(ids); got|=(base+0x20) in ids
        if not got: break
    return sup

def scan(e):
    e.init(); sup=supported(e,'01')
    print('01 supported',{c:[f'{p:02X}' for p in sorted(v)] for c,v in sup.items()})
    for c in ('0902','0904','090A'):
        for cid,ms in e.q(c).items():
            for m in ms: print(c,cid,re.sub(r'[^\x20-\x7e]+',' ',m[3:].decode('latin1')).strip())
    for c,n in (('03','stored'),('07','pending'),('0A','permanent')):
        r=e.q(c); print('DTC',n,'NO RESPONSE' if not r else '')
        for cid,ms in r.items():
            for m in ms: print('  ',cid,m.hex(),[dtc(m[i],m[i+1]) for i in range(2,len(m)-1,2) if m[i]|m[i+1]] if m[0]!=0x7F else 'REFUSED')
    for p in (0x01,0x03,0x1C,0x41,0x51): print(f'01{p:02X}',{c:[m[2:].hex() for m in ms] for c,ms in e.q(f'01{p:02X}').items()})
    allp=set().union(*sup.values()) if sup else set()
    print('NOW'); 
    for p in sorted(allp&PID.keys()):
        for cid,ms in e.q(f'01{p:02X}').items():
            for m in ms:
                if m[:2]==bytes([0x41,p]): print('  ',cid,PID[p][0],round(PID[p][1](m[2:]),2))
    print('FREEZE FRAME',{c:[(m.hex(),dtc(m[3],m[4])) for m in ms if len(m)>=5 and m[0]==0x42] for c,ms in e.q('020200').items()})
    for p in sorted(set().union(*supported(e,'02').values(),set())&PID.keys()):
        for cid,ms in e.q(f'02{p:02X}00').items():
            for m in ms:
                if m[:2]==bytes([0x42,p]): print('  ',cid,PID[p][0],round(PID[p][1](m[3:]),2))
    m6=supported(e,'06'); print('MODE06 monitors',{c:[f'{p:02X}' for p in sorted(v)] for c,v in m6.items()})
    for mid in sorted(set().union(*m6.values(),set())):
        if mid%0x20==0: continue
        for cid,ms in e.q(f'06{mid:02X}').items():
            for m in ms:
                if m[0]!=0x46: print('  ',cid,f'{mid:02X}',m.hex()); continue
                for i in range(1,len(m)-8,9):
                    a,t,u=m[i:i+3]; v,lo,hi=(int.from_bytes(m[i+j:i+j+2],'big') for j in (3,5,7))
                    if u>=0x80: v,lo,hi=map(s16,(v,lo,hi))
                    lab=f'MISFIRE cyl{a-0xA1}' if 0xA2<=a<=0xAD else 'MISFIRE all' if a==0xA1 else 'CAT B%d'%(a-0x20) if a in(0x21,0x22) else ''
                    lab+={0x0B:' avg last10 cycles',0x0C:' this cycle'}.get(t,'') if a>=0xA1 else ''
                    print(f'   {cid} MID{a:02X} TID{t:02X} U{u:02X} val={v} min={lo} max={hi} {"ok" if lo<=v<=hi else "FAIL"} {lab}')

def uds(e):
    e.init()
    M={'engine':(0x7E0,0x7E8),'trans':(0x7E1,0x7E9),'gateway':(0x710,0x77A),'ABS':(0x713,0x77D),'cluster':(0x714,0x77E),'airbag':(0x715,0x77F),'steering':(0x712,0x77C),'AWD':(0x71C,0x786),'body':(0x70E,0x778),'hvac':(0x746,0x7B0)}
    for n,(tx,rx) in M.items():
        for c in (f'ATSH{tx:03X}',f'ATCRA{rx:03X}',f'ATFCSH{tx:03X}','ATFCSD300000','ATFCSM1'): e.raw(c)
        for c in ('22F190','22F187','22F197','1902FF'):
            for cid,ms in e.q(c).items():
                for m in ms:
                    if m[0]==0x7F: print(n,c,f'refused NRC{m[2]:02X}' if len(m)>2 else m.hex())
                    elif m[0]==0x59: print(n,'DTCs',[(dtc(m[i],m[i+1])+f'-{m[i+2]:02X}',f'status{m[i+3]:02X}') for i in range(3,len(m)-3,4)])
                    else: print(n,c,cid,re.sub(r'[^\x20-\x7e]+',' ',m[3:].decode('latin1')).strip())
    for c in ('ATFCSM0','ATAR','ATD'): e.raw(c)

def live(e,secs,tag):
    e.init(); sup=set().union(*supported(e,'01').values(),set())
    slow=[p for p in (0x06,0x07,0x08,0x09,0x04,0x0B,0x10,0x0E,0x24,0x34,0x28,0x38,0x15,0x19,0x23,0x44,0x2E,0x05,0x42) if p in sup]
    f=csv.writer(open(f'{OUT}/live-{tag}.csv','w')); f.writerow(['t','sig','val']); t0=time.time(); k=0; D={}
    while time.time()-t0<secs:
        for p in (0x0C,slow[k%len(slow)]) if slow else (0x0C,):
            for m in e.q(f'01{p:02X}1',2).get('7E8',[]):
                if m[:2]==bytes([0x41,p]):
                    v=PID[p][1](m[2:]); D.setdefault(PID[p][0],[]).append(v); f.writerow([round(time.time()-t0,3),PID[p][0],round(v,3)])
        k+=1
    import statistics as st
    for n,v in D.items(): print(f'{n:10} n={len(v):4} mean={st.mean(v):8.2f} sd={st.pstdev(v):6.2f} min={min(v):8.2f} max={max(v):8.2f}')

def misfire(e):
    e.init()
    for p in (0x05,0x1F,0x0C,0x06,0x07):
        for m in e.q(f'01{p:02X}').get('7E8',[]):
            if m[:2]==bytes([0x41,p]): print(PID[p][0],round(PID[p][1](m[2:]),2))
    for a in range(0xA2,0xAE):
        for m in e.q(f'06{a:02X}').get('7E8',[]):
            if m[0]==0x46: print('cyl',a-0xA1,{{0x0B:'avg10',0x0C:'now'}.get(m[i+1],f'TID{m[i+1]:02X}'):W(m[i+3:i+5]) for i in range(1,len(m)-8,9)})
    for c,n in (('03','stored'),('07','pending')):
        print(n,[dtc(m[i],m[i+1]) for m in e.q(c).get('7E8',[]) if m[0]!=0x7F for i in range(2,len(m)-1,2) if m[i]|m[i+1]])

if __name__=='__main__':
    a=sys.argv[1] if len(sys.argv)>1 else ''
    if a not in ('selftest','misfire','scan','uds','live') or a=='live' and len(sys.argv)<4: sys.exit(__doc__)
    if a=='selftest':
        r=parse('7E8037F0322\r7E8 10 0B 46 A2 0B 24 00 05\r7E8 21 00 00 FF FF 00 00 00\r')
        assert r['7E8'][0]==bytes.fromhex('7f0322') and r['7E8'][1]==bytes.fromhex('46a20b2400050000ffff00'),r
        assert dtc(0x04,0x20)=='P0420' and dtc(0x03,0x01)=='P0301'; print('ok')
    else:
        e=Elm(); {'misfire':lambda:misfire(e),'scan':lambda:scan(e),'uds':lambda:uds(e),'live':lambda:live(e,float(sys.argv[2]),sys.argv[3])}[a]()
