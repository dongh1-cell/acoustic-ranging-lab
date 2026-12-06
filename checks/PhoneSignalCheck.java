import cn.iot.acoustic.Chirp;
import cn.iot.acoustic.Peak;
import cn.iot.acoustic.SignalKt;
import java.util.Random;

/** Runs the compiled Android detector on PCM without starting a microphone. */
class PhoneSignalCheck {
    public static void main(String[] args) {
        Random rng=new Random(7);
        for (int ms : new int[]{8,10,20}) {
            for (boolean up : new boolean[]{false,true}) {
                Chirp chirp=new Chirp(ms,up);
                short[] x=new short[5200];
                for (int i=0;i<x.length;i++) x[i]=(short)Math.round(rng.nextGaussian()*18);
                short[] direct=chirp.waveform(.26);
                short[] reflection=chirp.waveform(.43);
                int onset=1903;
                for (int i=0;i<direct.length;i++){
                    x[onset+i]+=direct[i];
                    x[onset+144+i]+=reflection[i];
                }
                Peak p=chirp.detect(x,709L);
                if (p==null || Math.abs(p.getSample()-(onset+709))>3)
                    throw new AssertionError("direct path "+ms+" "+up+" "+p);
                Double snr=SignalKt.remoteSnr(x,709L,p.getSample(),chirp.getN());
                if(snr==null || snr<25)throw new AssertionError("SNR "+snr);
                if(chirp.detect(new short[2100],0)!=null)throw new AssertionError("silence");
                for (int offset=0;offset<4;offset++) {
                    short[] strongEcho = new short[3200];
                    int directStart = 500+offset;
                    short[] quiet = chirp.waveform(.10);
                    short[] loud = chirp.waveform(.40);
                    for (int i=0;i<quiet.length;i++) {
                        strongEcho[directStart+i] += quiet[i];
                        strongEcho[directStart+144+i] += loud[i];
                    }
                    Peak arrival=chirp.detect(strongEcho,0);
                    if (arrival==null || Math.abs(arrival.getSample()-directStart)>3)
                        throw new AssertionError("strong reflection "+ms+" "+up+" "+arrival);
                }
            }
        }
        System.out.println("PASS: Android detector, 8/10/20 ms, both directions, strong echo, silence and SNR");
    }
}
