/* Super Mario Kart headless adapter: frame/NMI schedule, scripted input, dynamic-dispatch
 * log, summary line and PPM/WRAM dumps. Derived from the DKC3 project's headless adapter.
 *
 *   SMKHeadless ROM.sfc DSP1.bin [frames [out.ppm]]
 *
 * Built with SMK_WINDOW it opens a window, takes the keyboard or a game controller, plays
 * the audio and runs until Escape; SMK_RECORD then names a file that receives the input
 * as a script, so a session can be replayed headlessly.
 * SMK_INPUT_SCRIPT: "start end BUTTON[+BUTTON...] [period duty]" per line.
 * SMK_PPU_LOG=N: print frame N's PPU register writes, DMA transfers and interrupts in order;
 * SMK_PPU_LOG=layout: print every change of the OBJ and BG layout registers ($2101, $2107-$210C).
 * SMK_BLOCK_PROFILE=A-B: over frames A..B, count the guest blocks run and the hardware registers
 * read, and print the busiest of each: where the game's own instructions go.
 * SMK_EDGE_LOG: file for every dynamic dispatch. SMK_DUMP_EVERY: also dump every N frames. */
#include "snesrecomp/game/bootstrap.h"
#include "snesrecomp/game/runtime.h"
#include "snesrecomp/game/generated_support.h"
#include "snesrecomp/game/trace.h"
#include "snesrecomp/game_runtime.h"
#include "snesrecomp/runner.h"
#include "snesrecomp/support/crc32.h"
#include "snesrecomp/support/file.h"
#include "snesrecomp/dsp1_program.h"
#include "funcs.h"
#include <inttypes.h>
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if SMK_WINDOW
#define SDL_MAIN_HANDLED
#include <SDL.h>
#endif

enum { WIDTH=256, HEIGHT=224, AUDIO_FRAMES=534, ROM_BYTES=524288 };
extern const SrDsp1Program g_sr_dsp1_program; /* gen/dsp1_program.c */
static const SnesRunnerApi *api;
static jmp_buf done;
static unsigned frames, nmis, irqs, failures, context_checks, frame_limit=300;
static uint32_t resume_pc, nmi_vector, irq_vector, pixels[WIDTH*HEIGHT];
static uint64_t edges, edge_hash=UINT64_C(14695981039346656037), pcm_nonzero;
static unsigned pcm_peak, startup_blocks, dump_every;
static const char *dump_path;
static FILE *edge_log;

static void write_ppm(const char *path) {
    FILE *f=fopen(path,"wb");
    if(!f) {++failures; return;}
    fprintf(f,"P6\n%d %d\n255\n",WIDTH,HEIGHT);
    for(unsigned i=0;i<WIDTH*HEIGHT;++i) {fputc(pixels[i]>>16,f);fputc(pixels[i]>>8,f);fputc(pixels[i],f);}
    if(fclose(f)) ++failures;
}
static void after_frame(void) {
    if(!dump_every || !dump_path || frames%dump_every) return;
    char path[4096];
    int count=snprintf(path,sizeof path,"%s.%06u.ppm",dump_path,frames);
    if(count>0 && (size_t)count<sizeof path) write_ppm(path); else ++failures;
}

typedef struct { unsigned start, end, period, duty; uint32_t mask; } ScriptEntry;
static ScriptEntry *script;
static unsigned script_count, script_capacity;
/* The runner's packed button order, not the hardware joypad register word. */
enum { PAD_B, PAD_Y, PAD_SELECT, PAD_START, PAD_UP, PAD_DOWN, PAD_LEFT, PAD_RIGHT, PAD_A, PAD_X, PAD_L, PAD_R, PAD_BUTTONS };
static const char *const button_names[PAD_BUTTONS]={"B","Y","SELECT","START","UP","DOWN","LEFT","RIGHT","A","X","L","R"};
static uint32_t button_mask(char *names) {
    const char *const *order=button_names;
    uint32_t mask=0;
    for(char *name=strtok(names,"+");name;name=strtok(NULL,"+")) {
        unsigned bit=0;
        while(bit<12 && strcmp(name,order[bit])!=0) ++bit;
        if(bit==12) return UINT32_MAX;
        mask|=1u<<bit;
    }
    return mask;
}
static int load_input_script(const char *path) {
    FILE *f=fopen(path,"r");
    char line[256],names[128];
    if(!f) return 0;
    while(fgets(line,sizeof line,f)) {
        ScriptEntry e={0};
        int fields=sscanf(line,"%u %u %127s %u %u",&e.start,&e.end,names,&e.period,&e.duty);
        if(fields<=0 || line[strspn(line," \t")]=='#') continue;
        if((fields!=3 && fields!=5) || (e.mask=button_mask(names))==UINT32_MAX || e.end<=e.start ||
           (fields==5 && (e.period==0 || e.duty==0 || e.duty>e.period))) {fclose(f);return 0;}
        if(script_count==script_capacity) {
            unsigned capacity=script_capacity?script_capacity*2:256;
            ScriptEntry *grown=realloc(script,capacity*sizeof *script);
            if(!grown) {fclose(f);return 0;}
            script=grown; script_capacity=capacity;
        }
        script[script_count++]=e;
    }
    fclose(f);
    return script_count!=0;
}
static uint32_t scripted_input(void) {
    uint32_t mask=0;
    for(unsigned i=0;i<script_count;++i) {
        const ScriptEntry *e=&script[i];
        if(frames>=e->start && frames<e->end && (e->period==0 || (frames-e->start)%e->period<e->duty)) mask|=e->mask;
    }
    return mask;
}

#if SMK_WINDOW
/* A window to play in: keyboard or the first game controller, queued audio, and pacing to
 * the console's frame rate. Tab runs unpaced; Escape or closing the window ends the run. */
enum { WINDOW_SCALE=3 };
static SDL_Window *window;
static SDL_Renderer *renderer;
static SDL_Texture *texture;
static SDL_AudioDeviceID audio_device;
static SDL_GameController *controller;
static FILE *record;
static uint32_t record_mask;
static unsigned record_start;
static uint64_t next_frame_tick;
static int quit_requested, unpaced;

static void record_input(uint32_t mask) {
    if(!record || mask==record_mask) return;
    if(record_mask) {
        fprintf(record,"%u %u ",record_start,frames);
        for(unsigned bit=0,first=1;bit<PAD_BUTTONS;++bit)
            if(record_mask&(1u<<bit)) {fprintf(record,"%s%s",first?"":"+",button_names[bit]);first=0;}
        fputc('\n',record); fflush(record);
    }
    record_mask=mask; record_start=frames;
}
static uint32_t window_input(void) {
    static const struct { SDL_Scancode key; SDL_GameControllerButton button; unsigned bit; } map[]={
        {SDL_SCANCODE_Z,SDL_CONTROLLER_BUTTON_A,PAD_B},{SDL_SCANCODE_A,SDL_CONTROLLER_BUTTON_X,PAD_Y},
        {SDL_SCANCODE_X,SDL_CONTROLLER_BUTTON_B,PAD_A},{SDL_SCANCODE_S,SDL_CONTROLLER_BUTTON_Y,PAD_X},
        {SDL_SCANCODE_Q,SDL_CONTROLLER_BUTTON_LEFTSHOULDER,PAD_L},{SDL_SCANCODE_W,SDL_CONTROLLER_BUTTON_RIGHTSHOULDER,PAD_R},
        {SDL_SCANCODE_RETURN,SDL_CONTROLLER_BUTTON_START,PAD_START},{SDL_SCANCODE_RSHIFT,SDL_CONTROLLER_BUTTON_BACK,PAD_SELECT},
        {SDL_SCANCODE_UP,SDL_CONTROLLER_BUTTON_DPAD_UP,PAD_UP},{SDL_SCANCODE_DOWN,SDL_CONTROLLER_BUTTON_DPAD_DOWN,PAD_DOWN},
        {SDL_SCANCODE_LEFT,SDL_CONTROLLER_BUTTON_DPAD_LEFT,PAD_LEFT},{SDL_SCANCODE_RIGHT,SDL_CONTROLLER_BUTTON_DPAD_RIGHT,PAD_RIGHT}};
    SDL_Event event;
    while(SDL_PollEvent(&event)) {
        if(event.type==SDL_QUIT || (event.type==SDL_KEYDOWN && event.key.keysym.scancode==SDL_SCANCODE_ESCAPE)) quit_requested=1;
        else if(event.type==SDL_CONTROLLERDEVICEADDED && !controller) controller=SDL_GameControllerOpen(event.cdevice.which);
        else if(event.type==SDL_CONTROLLERDEVICEREMOVED && controller &&
                event.cdevice.which==SDL_JoystickInstanceID(SDL_GameControllerGetJoystick(controller))) {
            SDL_GameControllerClose(controller); controller=NULL;
        }
    }
    const Uint8 *keys=SDL_GetKeyboardState(NULL);
    uint32_t mask=0;
    for(unsigned i=0;i<sizeof map/sizeof map[0];++i)
        if(keys[map[i].key] || (controller && SDL_GameControllerGetButton(controller,map[i].button))) mask|=1u<<map[i].bit;
    if(controller) {
        const int x=SDL_GameControllerGetAxis(controller,SDL_CONTROLLER_AXIS_LEFTX), y=SDL_GameControllerGetAxis(controller,SDL_CONTROLLER_AXIS_LEFTY);
        if(x<-12000) mask|=1u<<PAD_LEFT;
        if(x>12000) mask|=1u<<PAD_RIGHT;
        if(y<-12000) mask|=1u<<PAD_UP;
        if(y>12000) mask|=1u<<PAD_DOWN;
    }
    unpaced=keys[SDL_SCANCODE_TAB];
    return mask;
}
static void window_present(const int16_t *pcm,unsigned samples) {
    SDL_UpdateTexture(texture,NULL,pixels,WIDTH*4);
    SDL_RenderClear(renderer);
    SDL_RenderCopy(renderer,texture,NULL,NULL);
    SDL_RenderPresent(renderer);
    /* Drop audio rather than fall behind: a queue past a fifth of a second is stale. */
    if(audio_device && !unpaced && SDL_GetQueuedAudioSize(audio_device)<32040u*4u/5u)
        SDL_QueueAudio(audio_device,pcm,samples*(unsigned)sizeof *pcm);
    const uint64_t frequency=SDL_GetPerformanceFrequency(), period=(uint64_t)((double)frequency/60.0988);
    uint64_t now=SDL_GetPerformanceCounter();
    if(unpaced || next_frame_tick==0 || now>next_frame_tick+period*4) next_frame_tick=now;
    while(!unpaced && now<next_frame_tick) {
        const uint64_t left=(next_frame_tick-now)*1000u/frequency;
        if(left>1) SDL_Delay((Uint32)(left-1));
        now=SDL_GetPerformanceCounter();
    }
    next_frame_tick+=period;
}
static int window_open(void) {
    SDL_SetMainReady();
    if(SDL_Init(SDL_INIT_VIDEO|SDL_INIT_AUDIO|SDL_INIT_GAMECONTROLLER)) return 0;
    window=SDL_CreateWindow("Super Mario Kart",SDL_WINDOWPOS_CENTERED,SDL_WINDOWPOS_CENTERED,WIDTH*WINDOW_SCALE,HEIGHT*WINDOW_SCALE,SDL_WINDOW_RESIZABLE);
    renderer=window?SDL_CreateRenderer(window,-1,SDL_RENDERER_ACCELERATED):NULL;
    if(renderer) SDL_RenderSetLogicalSize(renderer,WIDTH,HEIGHT);
    texture=renderer?SDL_CreateTexture(renderer,SDL_PIXELFORMAT_RGB888,SDL_TEXTUREACCESS_STREAMING,WIDTH,HEIGHT):NULL;
    if(!texture) return 0;
    SDL_AudioSpec want={.freq=32040,.format=AUDIO_S16SYS,.channels=2,.samples=1024};
    audio_device=SDL_OpenAudioDevice(NULL,0,&want,NULL,0);
    if(audio_device) SDL_PauseAudioDevice(audio_device,0);
    const char *path=getenv("SMK_RECORD");
    if(path && !(record=fopen(path,"w"))) return 0;
    return 1;
}
static void window_close(void) {
    record_input(0);
    if(record) fclose(record);
    if(controller) SDL_GameControllerClose(controller);
    if(audio_device) SDL_CloseAudioDevice(audio_device);
    SDL_Quit();
}
#endif

extern bool g_fail;
void RtlApuLock(void) {}
void RtlApuUnlock(void) {}
static void fail(const char *message) {
    fprintf(stderr,"smk: %s (frame=%u pc=%06X)\n",message,frames,resume_pc);
    ++failures; longjmp(done,1);
}
#if SNESRECOMP_WATCHDOG
static void watchdog(void) { fail("watchdog, not a frame boundary"); }
#endif
static void require(SrResult r,const char *message) { if(r!=SR_RESULT_OK) fail(message); }
static uint64_t generation(void) {
    SrGenerationSnapshot s={.struct_size=SR_GENERATION_SNAPSHOT_V2_SIZE};
    require(api->query_generations(RtlGameRunner(),&s),"generation"); return s.lifetime_generation;
}
static unsigned ppu_log_frame=UINT32_MAX;
/* Guest profile: blocks by PC (open-addressed) and register reads by address. */
enum { PROFILE_SLOTS=1<<16 };
static unsigned profile_from=UINT32_MAX, profile_to;
static struct { uint32_t pc; uint64_t count; } *profile_blocks;
static uint64_t profile_reads[0x4400], profile_block_total, profile_read_total;
static void profile_block(uint32_t pc) {
    unsigned slot=(pc*2654435761u)>>16;
    while(profile_blocks[slot].count && profile_blocks[slot].pc!=pc) slot=(slot+1)&(PROFILE_SLOTS-1);
    profile_blocks[slot].pc=pc; ++profile_blocks[slot].count; ++profile_block_total;
}
static void profile_report(void) {
    const double n=(double)(profile_to-profile_from+1);
    printf("guest profile, frames %u-%u: %.0f blocks and %.0f register reads per frame\n",profile_from,profile_to,(double)profile_block_total/n,(double)profile_read_total/n);
    for(int rank=0;rank<24;++rank) {
        unsigned best=0;
        for(unsigned i=1;i<PROFILE_SLOTS;++i) if(profile_blocks[i].count>profile_blocks[best].count) best=i;
        if(!profile_blocks[best].count) break;
        printf("  block %06X  %8.0f per frame  %4.1f%%\n",profile_blocks[best].pc,(double)profile_blocks[best].count/n,100.0*(double)profile_blocks[best].count/(double)profile_block_total);
        profile_blocks[best].count=0;
    }
    for(int rank=0;rank<8;++rank) {
        unsigned best=0;
        for(unsigned i=1;i<0x4400;++i) if(profile_reads[i]>profile_reads[best]) best=i;
        if(!profile_reads[best]) break;
        printf("  read  $%04X    %8.0f per frame\n",best,(double)profile_reads[best]/n);
        profile_reads[best]=0;
    }
}
static void observe(void *data,SrRunnerHandle *runner,const SrRunnerEvent *event) {
    (void)data; (void)runner;
    if(profile_blocks && frames>=profile_from && frames<=profile_to) {
        if(event->type==SR_EVENT_EXECUTION_BLOCK) profile_block(event->pc24);
        else if(event->type==SR_EVENT_REGISTER_READ && event->address<0x4400) {++profile_reads[event->address];++profile_read_total;}
    }
    if(ppu_log_frame==UINT32_MAX-1 && event->type==SR_EVENT_REGISTER_WRITE &&
       (event->address==0x2101 || (event->address>=0x2107 && event->address<=0x210c))) {
        static uint8_t last[16]; static uint8_t seen[16];
        unsigned i=event->address&15;
        if(!seen[i] || last[i]!=(uint8_t)event->value) {seen[i]=1;last[i]=(uint8_t)event->value;fprintf(stderr,"frame %u $%04X=%02X\n",frames,event->address,event->value&0xff);}
    }
    if(frames==ppu_log_frame) {
        if(event->type==SR_EVENT_REGISTER_WRITE && event->address>=0x2100 && event->address<=0x2133 && event->address!=0x2104 && event->address!=0x2118 && event->address!=0x2119 && event->address!=0x2122)
            fprintf(stderr,"ppu  $%04X=%02X pc=%06X\n",event->address,event->value&0xff,event->pc24);
        else if(event->type==SR_EVENT_DMA_BEGIN)
            fprintf(stderr,"dma  ch%u mode=%02X B=$21%02X A=%06X bytes=%u table=%04X\n",event->dma_channel,event->dma_mode,event->dma_b_address,event->dma_a_address24,event->dma_transfer_bytes,event->dma_table_address);
        else if(event->type==SR_EVENT_INTERRUPT)
            fprintf(stderr,"int  kind=%u flags=%X line=%d vector=%04X\n",(unsigned)event->interrupt_kind,event->flags,event->interrupt_scanline,event->interrupt_vector);
    }
    if(event->type==SR_EVENT_ERROR) {
        fprintf(stderr,"runtime error %u: %06X -> %06X (frame %u)\n",event->error_code,event->source_pc24,event->pc24,frames);
        ++failures;
    } else if(event->type==SR_EVENT_DYNAMIC_DISPATCH) {
        if(edge_log) fprintf(edge_log,"%u %06X %06X %u A=%04X X=%04X Y=%04X S=%04X\n",frames,event->source_pc24,event->pc24,event->cpu_flags&(SR_CPU_STATE_M_FLAG|SR_CPU_STATE_X_FLAG),g_cpu.A,g_cpu.X,g_cpu.Y,g_cpu.S);
        uint32_t words[]={event->source_pc24,event->pc24,event->cpu_flags&(SR_CPU_STATE_M_FLAG|SR_CPU_STATE_X_FLAG)};
        for(unsigned j=0;j<3;++j) for(unsigned k=0;k<4;++k)
            edge_hash=(edge_hash^(uint8_t)(words[j]>>(k*8)))*UINT64_C(1099511628211);
        ++edges;
        if(event->flags&SR_EVENT_DISPATCH_TRAPPED) {fprintf(stderr,"trapped: %06X -> %06X (frame %u)\n",event->source_pc24,event->pc24,frames);++failures;}
    }
}
static void interrupt(uint32_t vector,SrInterruptKind kind) {
    cpu_mirrors_to_p(&g_cpu);
    CpuState saved=g_cpu;
    const uint32_t interrupted_pc=resume_pc;
    int depth=g_recomp_stack_top;
    cpu_push_interrupt_frame(&g_cpu);
    cpu_write16(&g_cpu,0,(uint16_t)(g_cpu.S+2u),(uint16_t)interrupted_pc);
    g_cpu.PB=(uint8_t)(vector>>16);
    g_cpu.host_return_valid=0;
    g_cpu.P=(uint8_t)((g_cpu.P|CPU_P_I)&~CPU_P_D);
    cpu_p_to_mirrors(&g_cpu);
    RtlGameEmitInterrupt(kind,SR_EVENT_INTERRUPT_ENTER,vector,0,SR_INTERRUPT_SCANLINE_UNKNOWN,"compiled-interrupt");
    RecompReturn result=cpu_dispatch_pc_from(&g_cpu,vector,saved.S,interrupted_pc);
    RtlGameEmitInterrupt(kind,SR_EVENT_INTERRUPT_EXIT,vector,0,SR_INTERRUPT_SCANLINE_UNKNOWN,"compiled-interrupt");
    if(result==RECOMP_RETURN_PARKED_WAIT && !failures) {
        if(g_cpu_return_scope!=NULL) fail("parked interrupt leaked a call scope");
        return; /* the ROM deliberately replaced its waiting/interrupt context */
    }
    g_cpu.PB=saved.PB; g_cpu.host_return_valid=saved.host_return_valid;
    cpu_mirrors_to_p(&g_cpu);
    if(result!=RECOMP_RETURN_NORMAL||failures) fail("interrupt did not complete");
    if(saved.emulation || cpu_read16(&g_cpu,0,(uint16_t)(saved.S-2u))!=(uint16_t)interrupted_pc ||
       cpu_read8(&g_cpu,0,saved.S)!=saved.PB) fail("interrupt redirected hardware return");
    if(g_cpu.A!=saved.A||g_cpu.X!=saved.X||g_cpu.Y!=saved.Y||g_cpu.S!=saved.S||g_cpu.D!=saved.D||
       g_cpu.DB!=saved.DB||g_cpu.P!=saved.P||g_cpu.emulation!=saved.emulation||g_recomp_stack_top!=depth)
        fail("interrupt changed suspended CPU context");
    ++context_checks;
}
static void irq(void *data,uint32_t line) {
    (void)data;(void)line;
    if(g_cpu._flag_I) return;
    interrupt(irq_vector,SR_INTERRUPT_IRQ); ++irqs;
}
static void run_frame(void) {
    if(RtlGameFrameBegin()<0) fail("frame begin");
    int transition=RtlGameFrameComplete(RTL_GAME_FRAME_DISPATCH_NMI_IF_ENABLED);
    if(transition<0) fail("frame completion");
    if(transition&RTL_GAME_FRAME_NMI_ENTERED) {interrupt(nmi_vector,SR_INTERRUPT_NMI);++nmis;}
}
static void draw_frame(void) {
    SrPpuFramePolicy policy={.struct_size=SR_PPU_FRAME_POLICY_V2_SIZE};
    require(RtlGameApplyPpuFramePolicy(&policy),"frame policy");
    SrPpuScanoutRequest q={.struct_size=SR_PPU_SCANOUT_REQUEST_V2_SIZE,.lifetime_generation=generation(),.irq_callback=irq};
    SrPpuScanoutResult r={.struct_size=SR_PPU_SCANOUT_RESULT_V2_SIZE};
    require(api->run_ppu_scanout(RtlGameRunner(),&q,&r),"scanout");
}
static void checkpoint(CpuState *cpu,uint32_t pc) {
    (void)cpu; resume_pc=pc;
    if(frames==0 && ++startup_blocks>100000000u) fail("bounded startup block budget exceeded");
    if(failures || g_fail) fail("previous runtime diagnostic");
}
#ifdef SNESRECOMP_PTAIL_STATS
extern uint32_t g_sr_ptail_stats[256][3];
#endif
#ifdef SNESRECOMP_CALL_STATS
static void call_stats_tick(void) {
            /* SMK_CALL_STATS=A-B: per-frame averages of each call, return and transfer kind. */
            {static unsigned from,to; static int parsed; const char *text=getenv("SMK_CALL_STATS");
             if(!parsed) {parsed=1; if(!text || sscanf(text,"%u-%u",&from,&to)!=2) to=0;}
             static unsigned long long dsp1_from;
             if(to && frames==from) {memset(g_sr_call_stats,0,sizeof g_sr_call_stats); dsp1_from=RtlDsp1CheckedAccesses();
#ifdef SNESRECOMP_HDMA_STATS
                 {extern unsigned long long g_sr_hdma_stats[256]; memset(g_sr_hdma_stats,0,sizeof g_sr_hdma_stats);}
#endif
#ifdef SNESRECOMP_DISPATCH_STATS
                 {extern unsigned g_sr_dispatch_stats[2]; g_sr_dispatch_stats[0]=g_sr_dispatch_stats[1]=0;}
#endif
#ifdef SNESRECOMP_PTAIL_STATS
                 memset(g_sr_ptail_stats,0,sizeof g_sr_ptail_stats);
#endif
             }
             if(to && frames==to) {
                 static const char *const names[SR_STAT_COUNT]={"call","call_long","enter","enter_tail_context","return","return_balanced",
                     "return_owned_unwind","return_accepted","return_pushed_target","return_ancestor","return_unowned_tail","return_dispatch",
                     "leave_normal","leave_other","tail_owned","tail_unowned","paired_driver","paired_handed_up","dispatch_once","dispatch_leaf"};
                 if(RtlDsp1CheckedAccesses()) fprintf(stderr,"dsp1 %8.1f port accesses/frame (lockstep count)\n",(double)(RtlDsp1CheckedAccesses()-dsp1_from)/(to-from));
                 for(int i=0;i<SR_STAT_COUNT;i++) fprintf(stderr,"callstat %-22s %9.1f /frame\n",names[i],(double)g_sr_call_stats[i]/(to-from));
#ifdef SNESRECOMP_HDMA_STATS
                 {extern unsigned long long g_sr_hdma_stats[256];
                  for(int i=0;i<256;i++) if(g_sr_hdma_stats[i]) fprintf(stderr,"hdma $21%02X %8.1f writes/frame\n",i,(double)g_sr_hdma_stats[i]/(to-from));}
#endif
#ifdef SNESRECOMP_DISPATCH_STATS
                 {extern unsigned g_sr_dispatch_stats[2]; fprintf(stderr,"dispatch cache: %u misses, %u hits since start\n",g_sr_dispatch_stats[0],g_sr_dispatch_stats[1]);}
#endif
#ifdef SNESRECOMP_PTAIL_STATS
                 for(int i=0;i<256;i++) if(g_sr_ptail_stats[i][2]) fprintf(stderr,"ptail %06X -> %06X %8.1f /frame\n",g_sr_ptail_stats[i][0],g_sr_ptail_stats[i][1],(double)g_sr_ptail_stats[i][2]/(to-from));
#endif
             }}
}
#endif
static void one_frame(void) {
#ifdef SNESRECOMP_CALL_STATS
    call_stats_tick();
#endif
    uint32_t input=scripted_input();
#if SMK_WINDOW
    input|=window_input();
    record_input(input);
#endif
    RtlRunFrame(input);
    if(!RtlGameDrawPpuFrame()) fail("missing draw callback");
    int16_t pcm[AUDIO_FRAMES*2]; RtlRenderAudio(pcm,AUDIO_FRAMES,2);
#if SMK_WINDOW
    window_present(pcm,AUDIO_FRAMES*2);
    if(quit_requested) frame_limit=frames; /* ends the run at this frame boundary */
#endif
    for(unsigned i=0;i<AUDIO_FRAMES*2;++i) {
        int v=pcm[i]<0?-(int)pcm[i]:pcm[i];
        if(v) ++pcm_nonzero;
        if((unsigned)v>pcm_peak) pcm_peak=(unsigned)v;
    }
    ++frames; after_frame();
}
static void poll_wait(CpuState *cpu,uint32_t pc,uint32_t address,uint32_t width) {
    (void)address;(void)width;
    if(cpu!=&g_cpu||cpu->emulation) fail("native CPU required for poll");
    resume_pc=pc;
    one_frame();
    if(frames>=frame_limit) longjmp(done,1);
    WatchdogFrameStart();
}
static const RtlGameIdentity identity={.struct_size=RTL_GAME_IDENTITY_V1_SIZE,
    .game_id="smk",.display_name="Super Mario Kart",.save_name_prefix="smk"};
static const RtlGameExecutionApi execution={.struct_size=RTL_GAME_EXECUTION_API_V4_SIZE,
    .run_frame=run_frame,.draw_ppu_frame=draw_frame,.execution_checkpoint=checkpoint,.poll_wait=poll_wait};
static const RtlGameModule game={.abi_version=RTL_GAME_MODULE_ABI_VERSION,.struct_size=RTL_GAME_MODULE_V2_SIZE,
    .capabilities=RTL_GAME_MODULE_CAP_IDENTITY|RTL_GAME_MODULE_CAP_EXECUTION,.identity=&identity,.execution=&execution};

int main(int argc,char **argv) {
    if(argc<3) {fprintf(stderr,"usage: %s ROM.sfc DSP1.bin [frames [out.ppm]]\n",argv[0]);return 2;}
    const char *edge_path=getenv("SMK_EDGE_LOG");
    if(edge_path && !(edge_log=fopen(edge_path,"w"))) return 2;
#if SMK_WINDOW
    frame_limit=UINT32_MAX; /* until the window closes, unless a count is given */
#endif
    if(argc>3) { char *end; unsigned long n=strtoul(argv[3],&end,10); if(*end||n==0||n>1000000) return 2; frame_limit=(unsigned)n; }
    if(argc>4) dump_path=argv[4];
    const char *script_path=getenv("SMK_INPUT_SCRIPT");
    if(script_path && !load_input_script(script_path)) {fprintf(stderr,"bad SMK_INPUT_SCRIPT %s\n",script_path);return 2;}
    const char *every=getenv("SMK_DUMP_EVERY"); if(every) dump_every=(unsigned)strtoul(every,NULL,10);
    size_t size=0, firmware_size=0;
    uint8_t *rom=snesrecomp_read_whole_file(argv[1],&size);
    if(!rom||size!=ROM_BYTES||crc32_compute(rom,size)!=UINT32_C(0xCD80DB86)) {fprintf(stderr,"wrong Super Mario Kart (USA) ROM identity\n");free(rom);return 2;}
    uint8_t *firmware=snesrecomp_read_whole_file(argv[2],&firmware_size);
    if(!firmware) {fprintf(stderr,"cannot read DSP-1 firmware %s\n",argv[2]);free(rom);return 2;}
    api=sr_runner_get_api(SR_RUNNER_ABI_VERSION);
    if(!api||api->struct_size<SNES_RUNNER_API_INPUT_DEVICES_SIZE) {free(rom);free(firmware);return 2;}
    if(RtlRegisterGame(&game)!=SR_RESULT_OK||!SnesInit(rom,(int)size)) {free(rom);free(firmware);return 2;}
    /* The translated program runs the chip. SMK_DSP1 picks another arrangement for checking it:
     * "interpreter" runs the firmware alone, "lockstep" runs both and compares every access. */
    const char *dsp1_mode=getenv("SMK_DSP1");
    const int interpret=dsp1_mode && !strcmp(dsp1_mode,"interpreter"), lockstep=dsp1_mode && !strcmp(dsp1_mode,"lockstep");
    if(interpret ? !RtlAttachDsp1Firmware(firmware,firmware_size)
                 : !RtlAttachDsp1Program(&g_sr_dsp1_program,lockstep?firmware:NULL,firmware_size)) {
        fprintf(stderr,"%s is not a working DSP-1 firmware image\n",argv[2]);free(rom);free(firmware);return 2;
    }
    free(firmware);
    nmi_vector=*RomPtr(0xffea)|((uint32_t)*RomPtr(0xffeb)<<8);
    irq_vector=*RomPtr(0xffee)|((uint32_t)*RomPtr(0xffef)<<8);
    RtlReset(1);cpu_state_init(&g_cpu,g_ram);RtlSetAudioOutputRate(32040);
#if SMK_WINDOW
    if(!window_open()) {fprintf(stderr,"cannot open a window: %s\n",SDL_GetError());free(rom);return 2;}
#endif
#if SNESRECOMP_WATCHDOG
    g_watchdog_yield_hook=watchdog;
#endif
    if(setjmp(done)==0) {
        SrPpuOutputBindingRequest q={.struct_size=SR_PPU_OUTPUT_BINDING_REQUEST_V2_SIZE,.lifetime_generation=generation(),
            .kind=SR_PPU_OUTPUT_MAIN,.pixels=(uint8_t*)pixels,.pixel_byte_size=(uint64_t)WIDTH*HEIGHT*4,.pitch_bytes=WIDTH*4,.height_pixels=HEIGHT};
        require(api->bind_ppu_output_surface(RtlGameRunner(),&q),"bind canvas");
        const char *ppu_log=getenv("SMK_PPU_LOG"); if(ppu_log) ppu_log_frame=strcmp(ppu_log,"layout")?(unsigned)strtoul(ppu_log,NULL,10):UINT32_MAX-1; /* "layout": every change of the OBJ and BG layout registers */
        const char *profile=getenv("SMK_BLOCK_PROFILE");
        if(profile && sscanf(profile,"%u-%u",&profile_from,&profile_to)==2 && profile_to>=profile_from)
            profile_blocks=calloc(PROFILE_SLOTS,sizeof *profile_blocks);
        SrEventSubscription e={.struct_size=SR_EVENT_SUBSCRIPTION_V2_SIZE,.callback=observe,
            .event_mask=SR_EVENT_MASK_DYNAMIC_DISPATCH|SR_EVENT_MASK_ERROR|(ppu_log?SR_EVENT_MASK_REGISTER_ACCESS|SR_EVENT_MASK_DMA|SR_EVENT_MASK_INTERRUPT:0)|
                (profile_blocks?SR_EVENT_MASK_EXECUTION_BLOCK|SR_EVENT_MASK_REGISTER_ACCESS:0)};
        uint64_t token;require(api->subscribe_events(RtlGameRunner(),&e,&token),"subscribe");
        WatchdogFrameStart();
        CpuReturnScope owner;cpu_reset_scope_begin(&owner,&g_cpu);
        RecompReturn r=I_RESET_M1X1(&g_cpu);
        if(r==RECOMP_RETURN_TAILCALL) r=cpu_dispatch_pc_from(&g_cpu,g_tailcall_pc24,g_tailcall_miss_s,g_tailcall_src24);
        cpu_return_scope_end(&owner);
        if(r!=RECOMP_RETURN_PARKED_WAIT) fail("reset/mainline returned");
        while(frames<frame_limit) {
            if(g_cpu_return_scope!=NULL) fail("parked wait leaked a call scope");
            resume_pc=g_cpu_wait_resume_pc24;
            WatchdogFrameStart();
            one_frame();
        }
    }
    WatchdogFrameEnd();
#if SNESRECOMP_WATCHDOG
    g_watchdog_yield_hook=NULL;
#endif
#if SMK_WINDOW
    window_close();
#endif
    cpu_mirrors_to_p(&g_cpu);
    printf("frames=%u nmi=%u irq=%u context_checks=%u failures=%u watchdog=%d wram=%08X sram=%08X pixels=%08X edges=%" PRIu64 ":%016" PRIX64 " pcm_nonzero=%" PRIu64 " peak=%u\n",
        frames,nmis,irqs,context_checks,failures,g_watchdog_tripped,crc32_compute(g_ram,kSnesWramSize),crc32_compute(g_sram,(size_t)g_sram_size),
        crc32_compute((uint8_t*)pixels,(size_t)WIDTH*HEIGHT*4),edges,edge_hash,pcm_nonzero,pcm_peak);
    printf("A=%04X X=%04X Y=%04X S=%04X D=%04X DB=%02X PB=%02X P=%02X M=%u Xf=%u E=%u pc=%06X\n",
        g_cpu.A,g_cpu.X,g_cpu.Y,g_cpu.S,g_cpu.D,g_cpu.DB,g_cpu.PB,g_cpu.P,g_cpu.m_flag,g_cpu.x_flag,g_cpu.emulation,resume_pc);
    if(profile_blocks) profile_report();
    if(RtlDsp1CheckedAccesses()) printf("DSP-1 lockstep: %" PRIu64 " accesses compared, %s\n",RtlDsp1CheckedAccesses(),RtlDsp1Diverged()?"DIVERGED":"all equal");
    if(RtlDsp1Diverged()) ++failures;
    SrPpuStateSnapshot ppu={.struct_size=SR_PPU_STATE_SNAPSHOT_V2_SIZE};
    if(api->query_ppu_state(RtlGameRunner(),&ppu)==SR_RESULT_OK)
        printf("PPU live INIDISP=%02X mode=%u main=%02X sub=%02X\n",ppu.display_control,ppu.bg_mode,ppu.main_screen,ppu.sub_screen);
    if(dump_path) {
        write_ppm(dump_path);
        char ram_path[4096];
        int count=snprintf(ram_path,sizeof(ram_path),"%s.wram",dump_path);
        FILE *f=count>0 && (size_t)count<sizeof(ram_path) ? fopen(ram_path,"wb") : NULL;
        if(!f) ++failures;
        else { if(fwrite(g_ram,1,kSnesWramSize,f)!=kSnesWramSize) ++failures; if(fclose(f)) ++failures; }
    }
    SnesShutdown();free(rom);return failures?1:0;
}
