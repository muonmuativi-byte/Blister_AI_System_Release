"""In-memory MC packets + proposed Ladder scan model. NEVER a hardware transport."""
import struct
from gateway.plc.mc_udp import _ROUTE
from gateway.plc.result_mailbox import TX,ACK,MAGIC,VERSION,STATUS,get32,put32,crc,commit_token


class SimulatedMailbox:
    simulation_only=True

    def __init__(self,*,capacity=4):
        self.now=0.;self.epoch=1;self.lease=1;self.lease_deadline=2.
        self.ready=True;self.write_enabled=True;self.capacity=capacity
        self.local_test_isolation=True  # Simulator-only local PLC condition, never a PC field.
        self.words=[0]*64;self.previous=None;self.receipts={};self.identities=set()
        self.queue=[];self.accepted_count=0;self.highwater=0
        self.ack_sequence=0;self.ack_digest=0;self.status=STATUS['IDLE']
        self.packets=[];self.drop_commit_response_once=False;self.drop_ack=False

    def reset(self):
        epoch=self.epoch+1;now=self.now;capacity=self.capacity;isolation=self.local_test_isolation
        self.__init__(capacity=capacity);self.epoch=epoch;self.now=now;self.lease_deadline=now+2
        self.local_test_isolation=isolation

    def ack_words(self):
        if self.now>self.lease_deadline:
            self.lease+=1;self.lease_deadline=self.now+2
        w=[MAGIC,VERSION,int(self.ready and self.local_test_isolation),self.status]+[0]*12
        for offset,value in [(4,self.epoch),(6,self.lease),(8,self.ack_sequence),
                             (10,self.ack_digest),(12,self.accepted_count)]:put32(w,offset,value)
        put32(w,14,crc(w[:14]));return w

    def finish(self,seq,digest,status,*,remember=True):
        self.ack_sequence,self.ack_digest,self.status=seq,digest,STATUS[status]
        if remember:
            self.receipts[seq]=(digest,self.status);self.highwater=max(self.highwater,seq)
            self.lease+=1;self.lease_deadline=self.now+2

    def scan(self):
        w=list(self.words)
        if not w[63]:self.previous=None;return
        if self.previous!=w:self.previous=w;return  # stable snapshot across two scans
        seq,digest=get32(w,4),get32(w,61)
        if w[63]!=commit_token(seq) or get32(w,44)!=seq or crc(w[:61])!=digest:
            self.finish(seq,digest,'INCOMPLETE',remember=False);return
        if get32(w,6)!=self.epoch:
            self.finish(seq,digest,'EPOCH_MISMATCH',remember=False);return
        if seq in self.receipts:
            old_crc,old_status=self.receipts[seq]
            if old_crc!=digest:self.finish(seq,digest,'SEQUENCE_CONFLICT',remember=False)
            else:
                self.ack_sequence,self.ack_digest=seq,digest
                self.status=STATUS['DUPLICATE_ACCEPTED'] if old_status==STATUS['ACCEPTED_TEST'] else old_status
            return
        if seq<=self.highwater:self.finish(seq,digest,'SEQUENCE_CONFLICT',remember=False);return
        if get32(w,8)!=self.lease or self.now>self.lease_deadline:
            self.finish(seq,digest,'STALE');return
        if not self.ready or not self.local_test_isolation:self.finish(seq,digest,'NOT_READY');return
        if (w[:4]!=[MAGIC,VERSION,1,1] or w[11]!=1 or w[13:16]!=[0,0,0]
                or any(w[49:58]) or w[58]!=1 or any(w[59:61]) or seq==0 or w[10] not in range(5)
                or w[12]!=(1 if w[10]==0 else 0)
                or any(not any(w[o:o+8]) for o in (16,24,32))):
            self.finish(seq,digest,'INVALID_TEST_RECORD');return
        if w[10]==0:self.finish(seq,digest,'UNKNOWN_REJECTED');return
        identity=tuple(w[16:40])
        if identity in self.identities:self.finish(seq,digest,'DUPLICATE_OBJECT');return
        if len(self.queue)>=self.capacity:self.finish(seq,digest,'QUEUE_FULL');return
        self.queue.append(dict(sequence=seq,quality_code=w[10],identity=identity,
                               words=list(w),source='SIMULATED_TEST',machine_ready=False))
        self.identities.add(identity);self.accepted_count+=1
        self.finish(seq,digest,'ACCEPTED_TEST')

    def __call__(self,packet):
        self.packets.append(packet.hex(' '))
        if (len(packet)<21 or packet[:2]!=b'\x50\x00' or packet[2:7]!=_ROUTE
                or int.from_bytes(packet[7:9],'little')!=len(packet)-9 or packet[18]!=0xa8):
            raise ValueError('Malformed simulated MC packet')
        command=packet[11:15];addr=int.from_bytes(packet[15:18],'little');count=int.from_bytes(packet[19:21],'little')
        payload=b'';code=0
        if command==b'\x01\x14\x00\x00':
            if not TX<=addr<=addr+count-1<=TX+63 or len(packet)!=21+count*2:
                raise ValueError('Write outside simulated mailbox')
            if not self.write_enabled:code=0xC000  # synthetic rejection, not asserted real permission code
            else:
                self.words[addr-TX:addr-TX+count]=struct.unpack('<'+'H'*count,packet[21:])
                self.scan();self.scan()
                if addr==TX+63 and self.words[63] and self.drop_commit_response_once:
                    self.drop_commit_response_once=False;raise TimeoutError('SIMULATED lost commit response')
        elif command==b'\x01\x04\x00\x00' and addr==ACK and count==16 and len(packet)==21:
            if self.drop_ack:raise TimeoutError('SIMULATED missing ACK read')
            payload=struct.pack('<16H',*self.ack_words())
        else:raise ValueError('Unsupported simulated command/range')
        body=struct.pack('<H',code)+(payload if not code else _ROUTE+command)
        return b'\xd0\x00'+_ROUTE+struct.pack('<H',len(body))+body
