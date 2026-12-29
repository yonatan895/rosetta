package s390x.loaders;

import java.util.*;
import ghidra.program.model.data.*;
import ghidra.program.model.listing.*;
import ghidra.program.model.symbol.SourceType;

/**
 * Results and parameters of the C library's functions, written from the published interfaces of the C standard and POSIX. Ghidra's own archive of the C
 * library describes the one of Linux: its FILE, stat or passwd do not have the fields of z/OS, so that here such an object is only an address.
 * One letter for each: v nothing, i int, u unsigned, h short, l long, z size, c char, s text, p address, d double, f float, "." any number more.
 */
final class Runtime {
    private Runtime() {}
    private static final Map<String, String> TABLE = new HashMap<>();
    private static final Set<String> OPEN = new HashSet<>(), LAST = new HashSet<>();
    static {
        for (String line : String.join(" ",
            "printf:is. fprintf:ips. sprintf:iss. snprintf:iszs. vprintf:isp vfprintf:ipsp vsprintf:issp vsnprintf:iszsp scanf:is. fscanf:ips. sscanf:iss. vsscanf:issp perror:vs",
            "fopen:pss freopen:pssp fclose:ip fflush:ip fread:zpzzp fwrite:zpzzp fgetc:ip getc:ip getchar:i fgets:ssip gets:ss fputc:iip putc:iip putchar:ii fputs:isp puts:is ungetc:iip feof:ip ferror:ip clearerr:vp fseek:ipli ftell:lp rewind:vp fgetpos:ipp fsetpos:ipp",
            "setbuf:vps setvbuf:ipsiz fdopen:pis fileno:ip popen:pss pclose:ip tmpfile:p tmpnam:ss remove:is rename:iss mkstemp:is mktemp:ss fldata:isp getline:lppp getdelim:lppip",
            "malloc:pz calloc:pzz realloc:ppz free:vp memcpy:pppz memmove:pppz memset:ppiz memcmp:ippz memchr:ppiz memccpy:pppiz strlen:zs strnlen:zsz strcpy:sss strncpy:sssz strcat:sss strncat:sssz strcmp:iss strncmp:issz strcasecmp:iss strncasecmp:issz strcoll:iss strxfrm:zssz",
            "strchr:ssi strrchr:ssi strstr:sss strpbrk:sss strspn:zss strcspn:zss strtok:sss strtok_r:sssp strdup:ss strndup:ssz strerror:si strerror_r:iisz strsignal:si stpcpy:sss bcopy:vppz bzero:vpz bcmp:ippz index:ssi rindex:ssi",
            "atoi:is atol:ls atoll:ls atof:ds strtol:lspi strtoul:zspi strtoll:lspi strtoull:zspi strtod:dsp strtof:fsp abs:ii labs:ll llabs:ll div:pii rand:i srand:vu random:l srandom:vu qsort:vpzzp bsearch:pppzzp",
            "exit:vi _exit:vi _Exit:vi abort:v atexit:ip getenv:ss setenv:issi putenv:is unsetenv:is system:is __errno:p __errno2:i",
            "isalpha:ii isdigit:ii isalnum:ii isspace:ii isupper:ii islower:ii isprint:ii ispunct:ii iscntrl:ii isgraph:ii isxdigit:ii isblank:ii toupper:ii tolower:ii isascii:ii toascii:ii",
            "sin:dd cos:dd tan:dd asin:dd acos:dd atan:dd atan2:ddd sinh:dd cosh:dd tanh:dd exp:dd log:dd log10:dd log2:dd pow:ddd sqrt:dd fabs:dd floor:dd ceil:dd fmod:ddd modf:ddp frexp:ddp ldexp:ddi hypot:ddd cbrt:dd round:dd rint:dd trunc:dd",
            "time:lp clock:l difftime:dll mktime:lp ctime:sp asctime:sp gmtime:pp localtime:pp gmtime_r:ppp localtime_r:ppp strftime:zszsp gettimeofday:ipp sleep:uu usleep:iu alarm:uu nanosleep:ipp",
            "open:isi. creat:isi close:ii read:lipz write:lipz lseek:lili dup:ii dup2:iii pipe:ip fcntl:iii. ioctl:iii. fsync:ii ftruncate:iil truncate:isl access:isi unlink:is link:iss symlink:iss readlink:lssz stat:isp fstat:iip lstat:isp chmod:isi fchmod:iii chown:isii fchown:iiii utime:isp utimes:isp umask:ii",
            "mkdir:isi rmdir:is chdir:is getcwd:ssz opendir:ps readdir:pp closedir:ip rewinddir:vp isatty:ii ttyname:si realpath:sss mknod:isii mkfifo:isi glob:isipp globfree:vp basename:ss dirname:ss",
            "fork:i execv:isp execve:ispp execvp:isp execl:iss. execlp:iss. execle:iss. wait:ip waitpid:iipi kill:iii raise:ii signal:pip sigaction:iipp sigprocmask:iipp sigemptyset:ip sigfillset:ip sigaddset:ipi sigdelset:ipi sigismember:ipi pause:i",
            "getpid:i getppid:i getuid:u geteuid:u getgid:u getegid:u setuid:iu setgid:iu getpwnam:ps getpwuid:pu getgrnam:ps getgrgid:pu getlogin:s getpgrp:i setsid:i getgroups:iip uname:ip gethostname:isz sysconf:li pathconf:lsi getopt:iips getopt_long:iipspp",
            "setjmp:ip _setjmp:ip sigsetjmp:ipi longjmp:vpi _longjmp:vpi siglongjmp:vpi setlocale:sis localeconv:p nl_langinfo:si iconv_open:pss iconv:zppppp iconv_close:ip mbtowc:ipsz wctomb:isi mbstowcs:zpsz wcstombs:zspz mblen:isz",
            "socket:iiii bind:iipi listen:iii accept:iipp connect:iipi send:lipzi recv:lipzi sendto:lipzipi recvfrom:lipzipp shutdown:iii getsockopt:iiiipp setsockopt:iiiipi getsockname:iipp getpeername:iipp select:iipppp poll:ipui gethostbyname:ps getaddrinfo:issppp freeaddrinfo:vp gai_strerror:si htonl:uu ntohl:uu inet_addr:us inet_ntop:sipsu inet_pton:iisp",
            "mmap:ppziiil munmap:ipz mprotect:ipzi dlopen:psi dlsym:pps dlclose:ip dlerror:s __atoe:is __etoa:is __atoe_l:isi __etoa_l:isi __a2e_s:zs __e2a_s:zs __a2e_l:zsz __e2a_l:zsz regcomp:ipsi regexec:ipszpi regfree:vp regerror:zipsz",
            "pthread_create:ippp. pthread_join:iip pthread_mutex_init:ipp pthread_mutex_lock:ip pthread_mutex_unlock:ip pthread_mutex_destroy:ip pthread_self:l pthread_exit:vp pthread_cond_wait:ipp pthread_cond_signal:ip ctdli:ii. ctrace:is csnap:is cdump:is fetch:ps release:ip",
            // names of the variants for ASCII and for the X/Open standard
            "__open_ascii:isi. __close:ii __strerror_ascii:si __fprintf_a:ips. __printf_a:is. __sprintf_a:iss. __snprintf_a:iszs. __fopen_a:pss __getenv_a:ss __A00118:is. __A00152:ips. __A00265:ps __A00266:pu").split(" "))
            { int k = line.indexOf(':'); TABLE.put(line.substring(0, k), line.substring(k + 1)); }
        site();
    }
    /** functions that this site knows, from data/site/functions.txt; empty in the add-on as delivered */
    private static void site() {
        try {
            generic.jar.ResourceFile f = ghidra.framework.Application.getModuleDataFile("s390x", "site/functions.txt");
            for (String l : utilities.util.FileUtilities.getLines(f)) {
                l = l.replaceAll("#.*", "").trim(); int k = l.lastIndexOf(':'); if (k < 1) continue; String n = l.substring(0, k).trim(), t = l.substring(k + 1).trim();
                if (t.equals("?")) { OPEN.add(n); TABLE.remove(n); continue; } if (t.endsWith("!")) { LAST.add(n); t = t.substring(0, t.length() - 1); }
                if (t.matches("[viuhlzcspdf][iuhlzcspdf]*[.]?")) TABLE.put(n, t); else ghidra.util.Msg.error(Runtime.class, "data/site/functions.txt: not understood: " + l);
            }
        } catch (java.io.IOException e) { /* no such file: nothing of this site */ }
    }
    /** a function whose parameters stay unknown, as somebody at this site found */
    static boolean open(String name) { return OPEN.contains(name); }
    /** a function that does not come back, as this site knows */
    static boolean last(String name) { return LAST.contains(name) || ZosImage.LAST.contains(name); }

    static boolean knows(String name) { return TABLE.containsKey(name); }

    private static DataType type(char c, DataTypeManager m) {
        switch (c) {
            case 'v': return VoidDataType.dataType; case 'i': return IntegerDataType.dataType; case 'u': return UnsignedIntegerDataType.dataType; case 'h': return ShortDataType.dataType;
            case 'l': return LongDataType.dataType; case 'z': return UnsignedLongDataType.dataType; case 'c': return CharDataType.dataType; case 's': return new PointerDataType(CharDataType.dataType, m);
            case 'd': return DoubleDataType.dataType; case 'f': return FloatDataType.dataType; default: return new PointerDataType(VoidDataType.dataType, m);
        }
    }

    /** gives a function of the library its result and parameters; convention: null to leave it; hidden: a floating point result comes back through an address in front of the parameters */
    static boolean declare(Function f, String convention, boolean hidden) {
        String t = TABLE.get(f.getName()); if (t == null || f.getSignatureSource() == SourceType.USER_DEFINED) return false;
        try {
            Program p = f.getProgram(); DataTypeManager m = p.getDataTypeManager(); List<Parameter> par = new ArrayList<>(); DataType back = type(t.charAt(0), m); boolean more = t.endsWith(".");
            if (hidden && (t.charAt(0) == 'd' || t.charAt(0) == 'f')) { par.add(new ParameterImpl("result", new PointerDataType(back, m), p)); back = VoidDataType.dataType; }
            for (int k = 1; k < t.length() - (more ? 1 : 0); k++) par.add(new ParameterImpl(null, type(t.charAt(k), m), p));
            f.updateFunction(convention, new ReturnParameterImpl(back, p), par, Function.FunctionUpdateType.DYNAMIC_STORAGE_FORMAL_PARAMS, true, SourceType.IMPORTED); f.setVarArgs(more); return true;
        } catch (Exception e) { return false; }
    }
}
