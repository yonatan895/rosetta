"""The instructions of z/Architecture, taken from the SystemZ description of LLVM 21.1.8 (Apache License 2.0 with LLVM
Exceptions; licenses/vendored/llvm/LICENSE) and brought into the form below. A newer LLVM gives a newer table: nobody edits a line.

One line for each format: length in bytes, operands, then the instructions as mnemonic:operation code:facts.
An operand is a kind and the bits that hold it, counted from the left: r general, p pair of general, f floating-point, v vector, a access,
c control register, u unsigned, s signed number, j halfwords from the instruction; @ an address of displacement D, index X,
length L, length register R, vector index V and base B. Facts: w first operand written, W first two, i registers 0 to 3 may change too,
c sets the condition code, l reads storage, s writes storage, b branches, k branches with a return address; a number is the length of the storage operand."""

from typing import Final

TABLE: Final = """\
2  | pfpo:010A:ci pr:0101:c ptff:0104:cl sam24:010C: sam31:010D: sam64:010E: sckpf:0107: tam:010B:c trap2:01FF: upt:0102:cils
2 f8.4,f12.4 | adr:2A:wc aer:3A:wc aur:3E:wc awr:2E:wc axr:36:wc cdr:29:c cer:39:c ddr:2D:w der:3D:w hdr:24:w her:34:w lcdr:23:wc lcer:33:wc ldr:28:w ldxr:25:w ledr:35:w ler:38:w lndr:21:wc lner:31:wc lpdr:20:wc lper:30:wc ltdr:22:wc lter:32:wc mder:3C:w mdr:2C:w mxdr:27:w mxr:26:w sdr:2B:wc ser:3B:wc sur:3F:wc swr:2F:wc sxr:37:wc
2 p8.4,p12.4 | clcl:0F:Wcl mvcl:0E:Wcls
2 p8.4,r12.4 | dr:1D:w mr:1C:w
2 r8.4 | spm:04:c
2 r8.4,r12.4 | alr:1E:wc ar:1A:wc balr:05:ck basr:0D:ck bassm:0C:ck bctr:06:wb bsm:0B:b clr:15:c cr:19:c lcr:13:wc lnr:11:wc lpr:10:wc lr:18:w ltr:12:wc nr:14:wc or:16:wc slr:1F:wc sr:1B:wc xr:17:wc
2 u8.4,r12.4 | bcr:07:b
2 u8.8 | svc:0A:ck
4  | csch:B230:c hsch:B231:c ipk:B20B:i nnpa:B93B:cils palb:B248: pcc:B92C:cls pckmo:B928: ptlb:B20D: rchp:B23B:c rsch:B238:c sal:B237: schm:B23C:l tend:B2F8:c xsch:B276:c
4 @D=20.12;B=16.4 | cfc:B21A:cil lbear:B200:l8 lcctl:B284:cl8 lfas:B2BD:l4 lfpc:B29D:ls4 lpctl:B285:cl8 lpp:B280:l8 lpsw:82:cl8 lpswe:B2B2:cl16 lsctl:B287:cl msch:B232:cl pc:B218: qctri:B28E:s qpaci:B28F:cis qsi:B286:s rp:B277:c sac:B219: sacf:B279: sck:B204:cl8 sckc:B206:l8 sie:B214:cl siga:B274:c spka:B20A: spt:B208:l8 spx:B210:l4 srnm:B299: srnmb:B2B8: srnmt:B2B9: ssch:B233:cl ssm:80:l1 stap:B212:s2 stbear:B201:s8 stck:B205:cs8 stckc:B207:s8 stcke:B278:cs16 stckf:B27C:cs8 stcps:B23A:s stcrw:B239:cs stfl:B2B1:s4 stfle:B2B0:cis stfpc:B29C:ls4 stidp:B202:s8 stpt:B209:s8 stpx:B211:s4 stsch:B234:cs stsi:B27D:cis tabort:B2FC:s tpi:B236:cs trap4:B2FF: ts:93:cls1 tsch:B235:cs
4 @D=20.12;B=16.4,u8.8 | cli:95:cl mc:AF:k mvi:92:s ni:94:cls oi:96:cls stnsm:AC:s stosm:AD:s tm:91:cl xi:97:cls
4 a24.4,a28.4 | cpya:B24D:w
4 a24.4,r28.4 | sar:B24E:w tar:B24C:c
4 a8.4,a12.4,@D=20.12;B=16.4 | lam:9A:Wl stam:9B:s
4 c8.4,c12.4,@D=20.12;B=16.4 | lctl:B7:Wl stctl:B6:s
4 f16.4,f24.4,f28.4 | madbr:B31E:w madr:B33E:w maebr:B30E:w maer:B32E:w mayhr:B33C:w maylr:B338:w mayr:B33A:w msdbr:B31F:w msdr:B33F:w msebr:B30F:w mser:B32F:w myhr:B33D:w mylr:B339:w myr:B33B:w
4 f24.4 | lzdr:B375:w lzer:B374:w lzxr:B376:w
4 f24.4,f16.4,f28.4 | cpsdr:B372:w
4 f24.4,f16.4,f28.4,u20.4 | didbr:B35B:Wc diebr:B353:Wc qadtr:B3F5:W qaxtr:B3FD:W
4 f24.4,f16.4,r28.4 | iedtr:B3F6:w iextr:B3FE:w
4 f24.4,f16.4,r28.4,u20.4 | rrdtr:B3F7:W rrxtr:B3FF:W
4 f24.4,f28.4 | adbr:B31A:wc aebr:B30A:wc axbr:B34A:wc cdbr:B319:c cdtr:B3E4:c cebr:B309:c cedtr:B3F4:c cextr:B3FC:c cxbr:B349:c cxr:B369:c cxtr:B3EC:c ddbr:B31D:w debr:B30D:w dxbr:B34D:w dxr:B22D:w fidr:B37F:w fier:B377:w fixr:B367:w kdbr:B318:c kdtr:B3E0:c kebr:B308:c kxbr:B348:c kxtr:B3E8:c lcdbr:B313:wc lcdfr:B373:w lcebr:B303:wc lcxbr:B343:wc lcxr:B363:wc ldebr:B304:w lder:B324:w lexr:B366:w lndbr:B311:wc lndfr:B371:w lnebr:B301:wc lnxbr:B341:wc lnxr:B361:wc lpdbr:B310:wc lpdfr:B370:w lpebr:B300:wc lpxbr:B340:wc lpxr:B360:wc ltdbr:B312:wc ltdtr:B3D6:wc ltebr:B302:wc ltxbr:B342:wc ltxr:B362:wc ltxtr:B3DE:wc lxdbr:B305:w lxdr:B325:w lxebr:B306:w lxer:B326:w lxr:B365:w mdbr:B31C:w mdebr:B30C:w meebr:B317:w meer:B337:w mxbr:B34C:w mxdbr:B307:w sdbr:B31B:wc sebr:B30B:wc sqdbr:B315:w sqdr:B244:w sqebr:B314:w sqer:B245:w sqxbr:B316:w sqxr:B336:w sxbr:B34B:wc thder:B358:wc thdr:B359:wc
4 f24.4,f28.4,f16.4,u20.4 | adtra:B3D2:wc axtra:B3DA:wc ddtra:B3D1:w dxtra:B3D9:w mdtra:B3D0:w mxtra:B3D8:w sdtra:B3D3:wc sxtra:B3DB:wc
4 f24.4,f28.4,u20.4 | ldetr:B3D4:w lxdtr:B3DC:w
4 f24.4,p28.4 | cxstr:B3FB:w cxutr:B3FA:w
4 f24.4,r28.4 | cdfr:B3B5:w cdgr:B3C5:w cdstr:B3F3:w cdutr:B3F2:w cefr:B3B4:w cegr:B3C4:w cxfr:B3B6:w cxgr:B3C6:w ldgr:B3C1:w
4 f24.4,u16.4,f28.4 | tbdr:B351:wc tbedr:B350:wc
4 f24.4,u16.4,f28.4,u20.4 | fidbra:B35F:w fidtr:B3D7:w fiebra:B357:w fixbra:B347:w fixtr:B3DF:w ldxbra:B345:w ldxtr:B3DD:w ledbra:B344:w ledtr:B3D5:w lexbra:B346:w
4 f24.4,u16.4,r28.4,u20.4 | cdfbra:B395:w cdftr:B951:w cdgbra:B3A5:w cdgtra:B3F1:w cdlfbr:B391:w cdlftr:B953:w cdlgbr:B3A1:w cdlgtr:B952:w cefbra:B394:w cegbra:B3A4:w celfbr:B390:w celgbr:B3A0:w cxfbra:B396:w cxftr:B959:w cxgbra:B3A6:w cxgtra:B3F9:w cxlfbr:B392:w cxlftr:B95B:w cxlgbr:B3A2:w cxlgtr:B95A:w
4 f8.4,@D=20.12;X=12.4;B=16.4 | ad:6A:wcl8 ae:7A:wcl4 au:7E:wcl4 aw:6E:wcl8 cd:69:cl8 ce:79:cl4 dd:6D:wl8 de:7D:wl4 ld:68:wl8 le:78:wl4 md:6C:wl8 mde:7C:wl4 mxd:67:wl8 sd:6B:wcl8 se:7B:wcl4 std:60:s8 ste:70:s4 su:7F:wcl4 sw:6F:wcl8
4 p24.4 | msta:B247:
4 p24.4,f28.4 | cuxtr:B3EA:w
4 p24.4,f28.4,u20.4 | csxtr:B3EB:w
4 p24.4,p16.4,p28.4 | kma:B929:wcls kmctr:B92D:wcls
4 p24.4,p28.4 | cmpsc:B263:Wcils cu41:B9B2:Wcls cu42:B9B3:Wcls cuse:B257:Wcl km:B92E:Wcls kmc:B92F:Wcls kmf:B92A:Wcls kmo:B92B:Wcls ppno:B93C:Wcls sortl:B938:Wcls
4 p24.4,p28.4,r16.4 | dfltcc:B939:Wcls
4 p24.4,p28.4,u16.4 | cu12:B2A7:Wcls cu14:B9B0:Wcls cu21:B2A6:Wcls cu24:B9B1:Wcls
4 p24.4,r16.4,p28.4,u20.4 | crdte:B98F:c
4 p24.4,r28.4 | csp:B250:wcls cspg:B98A:wcls dlgr:B987:w dlr:B997:w dsgfr:B91D:w dsgr:B90D:w esta:B24A:wc flogr:B983:wc mlgr:B986:w mlr:B996:w tre:B2A5:Wls
4 p24.4,r28.4,r16.4 | mgrk:B9EC:w
4 p24.4,r28.4,u16.4 | troo:B993:Wcls trot:B992:Wcls trte:B9BF:cl trto:B991:Wcls trtre:B9BD:cl trtt:B990:Wcls
4 p8.4,@D=20.12;B=16.4 | slda:8F:wc sldl:8D:w srda:8E:wc srdl:8C:w
4 p8.4,@D=20.12;X=12.4;B=16.4 | d:5D:wl4 m:5C:wl4
4 p8.4,p12.4,@D=20.12;B=16.4 | cds:BB:wcls clcle:A9:Wcl mvcle:A8:Wcls
4 r24.4 | efpc:B38C:wls epair:B99A:w epar:B226:w esair:B99B:w esar:B227:w esea:B99D:w etnd:B2EC:w iac:B224:w ipm:B222:w ptf:B9A2:w sfasr:B385: sfpc:B384:ls ssair:B99F: ssar:B225:
4 r24.4,a28.4 | ear:B24F:w
4 r24.4,f28.4 | cudtr:B3E2:w eedtr:B3E5:w eextr:B3ED:w esdtr:B3E7:w esxtr:B3EF:w lgdr:B3CD:w
4 r24.4,f28.4,u20.4 | csdtr:B3E3:w
4 r24.4,p28.4 | cksm:B241:Wcl kdsa:B93A:cls kmac:B91E:cls
4 r24.4,p28.4,u16.4 | kimd:B93E:Wcls klmd:B93F:Wcls
4 r24.4,r16.4,r28.4,u20.4 | idte:B98E: lptea:B9AA:Wc rdp:B98B:
4 r24.4,r28.4 | agfr:B918:wc agr:B908:wc alcgr:B988:wc alcr:B998:wc algfr:B91A:wc algr:B90A:wc bakr:B240: bctgr:B946:wb bsa:B25A:w bsg:B258:w cgfr:B930:c cgr:B920:c chhr:B9CD:c chlr:B9DD:c clgfr:B931:c clgr:B921:c clhhr:B9CF:c clhlr:B9DF:c clst:B25D:Wcl clzg:B968:w ctzg:B969:w ecctr:B2E4:wc ecpga:B2ED:wc epctr:B2E5:wc epsw:B98D:W ereg:B249: eregg:B90E: irbm:B9AC:w iske:B229:w ivsk:B223:w lbr:B926:w lcgfr:B913:wc lcgr:B903:wc lgbr:B906:w lgfr:B914:w lghr:B907:w lgr:B904:w lhr:B927:w llcr:B994:w llgcr:B984:w llgfr:B916:w llghr:B985:w llgtr:B917:w llhr:B995:w lngfr:B911:wc lngr:B901:wc lpgfr:B910:wc lpgr:B900:wc lrvgr:B90F:w lrvr:B91F:w ltgfr:B912:wc ltgr:B902:wc lura:B24B:wl lurag:B905:wl msgfr:B91C:w msgr:B90C:w msr:B252:w mvpg:B254:cls mvst:B255:Wcls ngr:B980:wc ogr:B981:wc pfmf:B9AF: pgin:B22E:cls pgout:B22F:cls pt:B228: pti:B99E: rrbe:B22A:c rrbm:B9AE:w scctr:B2E0:c sgfr:B919:wc sgr:B909:wc slbgr:B989:wc slbr:B999:wc slgfr:B91B:wc slgr:B90B:wc spctr:B2E1:c srst:B25E:Wcl srstu:B9BE:Wcl stura:B246:s sturg:B925:s tb:B22C:cis tpei:B9A1:wc xgr:B982:wc
4 r24.4,r28.4,r16.4 | agrk:B9E8:wc ahhhr:B9C8:wc ahhlr:B9D8:wc algrk:B9EA:wc alhhhr:B9CA:wc alhhlr:B9DA:wc alrk:B9FA:wc ark:B9F8:wc bdepg:B96D:w bextg:B96C:w msgrkc:B9ED:wc msrkc:B9FD:wc ncgrk:B9E5:wc ncrk:B9F5:wc ngrk:B9E4:wc nngrk:B964:wc nnrk:B974:wc nogrk:B966:wc nork:B976:wc nrk:B9F4:wc nxgrk:B967:wc nxrk:B977:wc ocgrk:B965:wc ocrk:B975:wc ogrk:B9E6:wc ork:B9F6:wc sgrk:B9E9:wc shhhr:B9C9:wc shhlr:B9D9:wc slgrk:B9EB:wc slhhhr:B9CB:wc slhhlr:B9DB:wc slrk:B9FB:wc srk:B9F9:wc xgrk:B9E7:wc xrk:B9F7:wc
4 r24.4,r28.4,r16.4,u20.4 | ipte:B221: selfhr:B9C0:w selgr:B9E3:w selr:B9F0:w
4 r24.4,r28.4,u16.4 | cgrt:B960: clgrt:B961: clrt:B973: crt:B972: locfhr:B9E0:w locgr:B9E2:w locr:B9F2:w popcnt:B9E1:wc ppa:B2E8: sske:B22B:c
4 r24.4,u16.4,f28.4 | cfdr:B3B9:wc cfer:B3B8:wc cfxr:B3BA:wc cgdr:B3C9:wc cger:B3C8:wc cgxr:B3CA:wc
4 r24.4,u16.4,f28.4,u20.4 | cfdbra:B399:wc cfdtr:B941:wc cfebra:B398:wc cfxbra:B39A:wc cfxtr:B949:wc cgdbra:B3A9:wc cgdtra:B3E1:wc cgebra:B3A8:wc cgxbra:B3AA:wc cgxtra:B3E9:wc clfdbr:B39D:wc clfdtr:B943:wc clfebr:B39C:wc clfxbr:B39E:wc clfxtr:B94B:wc clgdbr:B3AD:wc clgdtr:B942:wc clgebr:B3AC:wc clgxbr:B3AE:wc clgxtr:B94A:wc
4 r8.4,@D=20.12;B=16.4 | sla:8B:wc sll:89:w sra:8A:wc srl:88:w
4 r8.4,@D=20.12;X=12.4;B=16.4 | a:5A:wcl4 ah:4A:wcl2 al:5E:wcl4 bal:45:ck bas:4D:ck bct:46:wb c:59:cl4 ch:49:cl2 cl:55:cl4 cvb:4F:wl8 cvd:4E:s8 ex:44: ic:43:wl1 l:58:wl4 la:41:w lae:51:w lh:48:wl2 lra:B1:wc mh:4C:wl2 ms:71:wl4 n:54:wcl4 o:56:wcl4 s:5B:wcl4 sh:4B:wcl2 sl:5F:wcl4 st:50:s4 stc:42:s1 sth:40:s2 x:57:wcl4
4 r8.4,j16.16 | bras:A75:ck brct:A76:wcb brctg:A77:wcb
4 r8.4,r12.4,@D=20.12;B=16.4 | bxh:86:wb bxle:87:wb cs:BA:wcls diag:83:k lm:98:Wl sigp:AE:c stm:90:s trace:99:l
4 r8.4,r12.4,j16.16 | brxh:84:wcb brxle:85:wcb
4 r8.4,s16.16 | aghi:A7B:wc ahi:A7A:wc cghi:A7F:c chi:A7E:c lghi:A79:w lhi:A78:w mghi:A7D:w mhi:A7C:w
4 r8.4,u12.4,@D=20.12;B=16.4 | clm:BD:cl icm:BF:wcl stcm:BE:s
4 r8.4,u16.16 | iihh:A50:w iihl:A51:w iilh:A52:w iill:A53:w llihh:A5C:w llihl:A5D:w llilh:A5E:w llill:A5F:w nihh:A54:wc nihl:A55:wc nilh:A56:wc nill:A57:wc oihh:A58:wc oihl:A59:wc oilh:A5A:wc oill:A5B:wc tmhh:A72:c tmhl:A73:c tmlh:A70:c tmll:A71:c
4 u24.4,u28.4 | niai:B2FA:
4 u8.4,@D=20.12;X=12.4;B=16.4 | bc:47:b
4 u8.4,j16.16 | brc:A74:b
6 @D=20.12;B=16.4,@D=36.12;B=32.4 | lasp:E500:c mvcdk:E50F:ls mvcrl:E50A:ls mvcsk:E50E:ls strag:E502:s tprot:E501:c
6 @D=20.12;B=16.4,@D=36.12;B=32.4,r8.4 | csst:C82:cls ectg:C81:il mvcos:C80:ls
6 @D=20.12;B=16.4,@D=36.12;L=8.8;B=32.4 | pka:E9:ls pku:E1:ls
6 @D=20.12;B=16.4,s32.16 | cghsi:E558:cl chhsi:E554:cl chsi:E55C:cl mvghi:E548:s mvhhi:E544:s mvhi:E54C:s
6 @D=20.12;B=16.4,u32.16 | clfhsi:E55D:cl clghsi:E559:cl clhhsi:E555:cl tbegin:E560:cs tbeginc:E561:cs
6 @D=20.12;L=8.4;B=16.4 | tp:EBC0:cl
6 @D=20.12;L=8.4;B=16.4,@D=36.12;B=32.4,u12.4 | srp:F0:cls
6 @D=20.12;L=8.4;B=16.4,@D=36.12;L=12.4;B=32.4 | ap:FA:cls cp:F9:cl dp:FD:ls mp:FC:ls mvo:F1:ls pack:F2:ls sp:FB:cls unpk:F3:ls zap:F8:cls
6 @D=20.12;L=8.8;B=16.4,@D=36.12;B=32.4 | clc:D5:cl ed:DE:cls edmk:DF:cils mvc:D2:ls mvcin:E8:ls mvn:D1:ls mvz:D3:ls nc:D4:cls oc:D6:cls tr:DC:ls trt:DD:cil trtr:D0:cil unpka:EA:cls unpku:E2:cls xc:D7:cls
6 @D=20.12;R=8.4;B=16.4,@D=36.12;B=32.4,r12.4 | mvck:D9:cls mvcp:DA:cls mvcs:DB:cls
6 @D=32.8+20.12;B=16.4 | lpswey:EB71:cl16
6 @D=32.8+20.12;B=16.4,s8.8 | agsi:EB7A:cls algsi:EB7E:cls alsi:EB6E:cls asi:EB6A:cls
6 @D=32.8+20.12;B=16.4,u8.8 | cliy:EB55:cl mviy:EB52:s niy:EB54:cls oiy:EB56:cls tmy:EB51:cl xiy:EB57:cls
6 a8.4,a12.4,@D=32.8+20.12;B=16.4 | lamy:EB9A:Wl stamy:EB9B:s
6 c8.4,c12.4,@D=32.8+20.12;B=16.4 | lctlg:EB2F:Wl stctg:EB25:s
6 f32.4,@D=20.12;L=8.8;B=16.4,u36.4 | cdpt:EDAE:wl cdzt:EDAA:wl cpdt:EDAC:s cpxt:EDAD:s cxpt:EDAF:wl cxzt:EDAB:wl czdt:EDA8:s czxt:EDA9:s
6 f32.4,f8.4,@D=20.12;X=12.4;B=16.4 | mad:ED3E:wl8 madb:ED1E:wl8 mae:ED2E:wl4 maeb:ED0E:wl4 may:ED3A:wl8 mayh:ED3C:wl8 mayl:ED38:wl8 msd:ED3F:wl8 msdb:ED1F:wl8 mse:ED2F:wl4 mseb:ED0F:wl4 my:ED3B:wl8 myh:ED3D:wl8 myl:ED39:wl8 sldt:ED40:wl slxt:ED48:wl srdt:ED41:wl srxt:ED49:wl
6 f8.4,@D=20.12;X=12.4;B=16.4 | adb:ED1A:wcl8 aeb:ED0A:wcl4 cdb:ED19:cl8 ceb:ED09:cl4 ddb:ED1D:wl8 deb:ED0D:wl4 kdb:ED18:cl8 keb:ED08:cl4 lde:ED24:wl4 ldeb:ED04:wl4 lxd:ED25:wl8 lxdb:ED05:wl8 lxe:ED26:wl4 lxeb:ED06:wl4 mdb:ED1C:wl8 mdeb:ED0C:wl4 mee:ED37:wl4 meeb:ED17:wl4 mxdb:ED07:wl8 sdb:ED1B:wcl8 seb:ED0B:wcl4 sqd:ED35:wl8 sqdb:ED15:wl8 sqe:ED34:wl4 sqeb:ED14:wl4 tcdb:ED11:c tceb:ED10:c tcxb:ED12:c tdcdt:ED54:c tdcet:ED50:c tdcxt:ED58:c tdgdt:ED55:c tdget:ED51:c tdgxt:ED59:c
6 f8.4,@D=32.8+20.12;X=12.4;B=16.4 | ldy:ED65:wl8 ley:ED64:wl4 stdy:ED67:s8 stey:ED66:s4
6 p8.4,@D=20.12;B=16.4,@D=36.12;B=32.4 | lpd:C84:wcl lpdg:C85:wcl
6 p8.4,@D=32.8+20.12;X=12.4;B=16.4 | dl:E397:wl4 dlg:E387:wl8 dsg:E30D:wl8 dsgf:E31D:wl4 lpq:E38F:wl16 mfy:E35C:wl4 mg:E384:wl8 ml:E396:wl4 mlg:E386:wl8 stpq:E38E:s16
6 p8.4,p12.4,@D=32.8+20.12;B=16.4 | cdsg:EB3E:wcls cdsy:EB31:wcls clclu:EB8F:Wcl mvclu:EB8E:Wcls
6 r8.4,@D=20.12;B=16.4,@D=36.12;B=32.4 | cal:C86:wcl calg:C87:wcl calgf:C8F:wcl
6 r8.4,@D=20.12;B=16.4,r12.4,@D=36.12;B=32.4 | plo:EE:cls
6 r8.4,@D=20.12;X=12.4;B=16.4,u32.4 | lcbb:E727:wc
6 r8.4,@D=32.8+20.12;B=16.4,u12.4 | loc:EBF2:wl4 locfh:EBE0:wl4 locg:EBE2:wl8 stoc:EBF3:s4 stocfh:EBE1:s4 stocg:EBE3:s8
6 r8.4,@D=32.8+20.12;X=12.4;B=16.4 | ag:E308:wcl8 agf:E318:wcl4 agh:E338:wcl2 ahy:E37A:wcl2 alc:E398:wcl4 alcg:E388:wcl8 alg:E30A:wcl8 algf:E31A:wcl4 aly:E35E:wcl4 ay:E35A:wcl4 bctg:E346:wb cg:E320:cl8 cgf:E330:cl4 cgh:E334:cl2 chf:E3CD:cl4 chy:E379:cl2 clg:E321:cl8 clgf:E331:cl4 clhf:E3CF:cl4 cly:E355:cl4 cvbg:E30E:wl8 cvby:E306:wl4 cvdg:E32E:s8 cvdy:E326:s4 cy:E359:cl4 icy:E373:wl1 laey:E375:w lat:E39F:wl4 lay:E371:w lb:E376:wl1 lbh:E3C0:wl1 lfh:E3CA:wl4 lfhat:E3C8:wl4 lg:E304:wl8 lgat:E385:wl8 lgb:E377:wl1 lgf:E314:wl4 lgg:E34C:wl8 lgh:E315:wl2 lgsc:E34D:l lhh:E3C4:wl2 lhy:E378:wl2 llc:E394:wl1 llch:E3C2:wl1 llgc:E390:wl1 llgf:E316:wl4 llgfat:E39D:wl4 llgfsg:E348:wl4 llgh:E391:wl2 llgt:E317:wl4 llgtat:E39C:wl4 llh:E395:wl2 llhh:E3C6:wl2 llxab:E361:w llxaf:E365:w llxag:E367:w llxah:E363:w llxaq:E369:w llzrgf:E33A:wl4 lrag:E303:wc lray:E313:wc lrv:E31E:wl4 lrvg:E30F:wl8 lrvh:E31F:wl2 lt:E312:wcl4 ltg:E302:wcl8 ltgf:E332:wcl4 lxab:E360:w lxaf:E364:w lxag:E366:w lxah:E362:w lxaq:E368:w ly:E358:wl4 lzrf:E33B:wl4 lzrg:E32A:wl8 mgh:E33C:wl2 mhy:E37C:wl2 msc:E353:wcl4 msg:E30C:wl8 msgc:E383:wcl8 msgf:E31C:wl4 msy:E351:wl4 ng:E380:wcl8 ntstg:E325:s8 ny:E354:wcl4 og:E381:wcl8 oy:E356:wcl4 sg:E309:wcl8 sgf:E319:wcl4 sgh:E339:wcl2 shy:E37B:wcl2 slb:E399:wcl4 slbg:E389:wcl8 slg:E30B:wcl8 slgf:E31B:wcl4 sly:E35F:wcl4 stch:E3C3:s1 stcy:E372:s1 stfh:E3CB:s4 stg:E324:s8 stgsc:E349:s sthh:E3C7:s2 sthy:E370:s2 strv:E33E:s4 strvg:E32F:s8 strvh:E33F:s2 sty:E350:s4 sy:E35B:wcl4 xg:E382:wcl8 xy:E357:wcl4
6 r8.4,j16.32 | brasl:C05:ck brcth:CC6:wb cgfrl:C6C:cl cghrl:C64:cl cgrl:C68:cl chrl:C65:cl clgfrl:C6E:cl clghrl:C66:cl clgrl:C6A:cl clhrl:C67:cl clrl:C6F:cl crl:C6D:cl exrl:C60: larl:C00:w lgfrl:C4C:wl lghrl:C44:wl lgrl:C48:wl lhrl:C45:wl llgfrl:C4E:wl llghrl:C46:wl llhrl:C42:wl lrl:C4D:wl stgrl:C4B:s sthrl:C47:s strl:C4F:s
6 r8.4,r12.4,@D=20.12;B=16.4,@D=36.12;B=32.4 | lmd:EF:Wl
6 r8.4,r12.4,@D=32.8+20.12;B=16.4 | bxhg:EB44:wb bxleg:EB45:wb csg:EB30:wcls csy:EB14:wcls ecag:EB4C:w laa:EBF8:wcls laag:EBE8:wcls laal:EBFA:wcls laalg:EBEA:wcls lan:EBF4:wcls lang:EBE4:wcls lao:EBF6:wcls laog:EBE6:wcls lax:EBF7:wcls laxg:EBE7:wcls lmg:EB04:Wl lmh:EB96:Wl lmy:EB98:Wl pfcr:EB16:wcls rll:EB1D:w rllg:EB1C:w slag:EB0B:wc slak:EBDD:wc sllg:EB0D:w sllk:EBDF:w srag:EB0A:wc srak:EBDC:wc srlg:EB0C:w srlk:EBDE:w stmg:EB24:s stmh:EB26:s stmy:EB90:s tracg:EB0F:l
6 r8.4,r12.4,j16.16 | brxhg:EC44:wcb brxlg:EC45:wcb
6 r8.4,r12.4,s16.16 | aghik:ECD9:wc ahik:ECD8:wc alghsik:ECDB:wc alhsik:ECDA:wc
6 r8.4,r12.4,u16.8,u24.8,u32.8 | risbg:EC55:wc risbgn:EC59:w risbhg:EC5D:w risblg:EC51:w rnsbg:EC54:wc rosbg:EC56:wc rxsbg:EC57:wc
6 r8.4,r12.4,u32.4,@D=20.12;B=16.4 | cgrb:ECE4:b clgrb:ECE5:b clrb:ECF7:b crb:ECF6:b
6 r8.4,r12.4,u32.4,j16.16 | cgrj:EC64:cb clgrj:EC65:cb clrj:EC77:cb crj:EC76:cb
6 r8.4,s16.16,u12.4 | locghi:EC46:w lochhi:EC4E:w lochi:EC42:w
6 r8.4,s16.16,u32.4 | cgit:EC70: cit:EC72:
6 r8.4,s16.32 | afi:C29:wc agfi:C28:wc aih:CC8:wc alsih:CCA:wc alsihn:CCB:w cfi:C2D:c cgfi:C2C:c cih:CCD:c lgfi:C01:w msfi:C21:w msgfi:C20:w
6 r8.4,s32.8,u12.4,@D=20.12;B=16.4 | cgib:ECFC:b cib:ECFE:b
6 r8.4,s32.8,u12.4,j16.16 | cgij:EC7C:cb cij:EC7E:cb
6 r8.4,u12.4,@D=32.8+20.12;B=16.4 | clgt:EB2B: clmh:EB20:cl clmy:EB21:cl clt:EB23: icmh:EB80:wcl icmy:EB81:wcl stcmh:EB2C:s stcmy:EB2D:s
6 r8.4,u16.16,u32.4 | clfit:EC73: clgit:EC71:
6 r8.4,u16.32 | alfi:C2B:wc algfi:C2A:wc clfi:C2F:c clgfi:C2E:c clih:CCF:c iihf:C08:w iilf:C09:w llihf:C0E:w llilf:C0F:w nihf:C0A:wc nilf:C0B:wc oihf:C0C:wc oilf:C0D:wc slfi:C25:wc slgfi:C24:wc xihf:C06:wc xilf:C07:wc
6 r8.4,u32.8,u12.4,@D=20.12;B=16.4 | clgib:ECFD:b clib:ECFF:b
6 r8.4,u32.8,u12.4,j16.16 | clgij:EC7D:cb clij:EC7F:cb
6 r8.4,v37.1+12.4,@D=20.12;B=16.4,u32.4 | vlgv:E721:w
6 r8.4,v37.1+12.4,u24.4,u28.4 | vcvb:E650:wc vcvbg:E652:wc
6 u8.4,@D=32.8+20.12;X=12.4;B=16.4 | bic:E347:lb pfd:E336:ls
6 u8.4,j12.12,j24.24 | bprp:C5:
6 u8.4,j16.32 | brcl:C04:b pfdrl:C62:ls
6 u8.4,j32.16,@D=20.12;B=16.4 | bpp:C7:
6 v36.1+8.4,@D=20.12;V=37.1+12.4;B=16.4,u32.4 | vgef:E713:wl4 vgeg:E712:wl8 vscef:E71B:s4 vsceg:E71A:s8
6 v36.1+8.4,@D=20.12;X=12.4;B=16.4,u32.4 | vl:E706:wl16 vlbb:E707:wl vlbr:E606:wl vlbrrep:E605:wl vleb:E700:wl1 vlebrf:E603:wl4 vlebrg:E602:wl8 vlebrh:E601:wl2 vlef:E703:wl4 vleg:E702:wl8 vleh:E701:wl2 vler:E607:wl vllebrz:E604:wl vllez:E704:wl vlrep:E705:wl vst:E70E:s16 vstbr:E60E:s vsteb:E708:s1 vstebrf:E60B:s4 vstebrg:E60A:s8 vstebrh:E609:s2 vstef:E70B:s4 vsteg:E70A:s8 vsteh:E709:s2 vster:E60F:s
6 v36.1+8.4,r12.4,@D=20.12;B=16.4 | vll:E737:wl vstl:E73F:s
6 v36.1+8.4,r12.4,@D=20.12;B=16.4,u32.4 | vlvg:E722:w
6 v36.1+8.4,r12.4,r16.4 | vlvgp:E762:w
6 v36.1+8.4,r12.4,u28.8,u24.4 | vcvd:E658:wc vcvdg:E65A:wc
6 v36.1+8.4,s16.16,u32.4 | vleib:E740:w vleif:E743:w vleig:E742:w vleih:E741:w vrepi:E745:w
6 v36.1+8.4,u16.16 | vgbm:E744:w
6 v36.1+8.4,u16.16,u32.4 | vlip:E649:w
6 v36.1+8.4,u16.8,u24.8,u32.4 | vgm:E746:w
6 v36.1+8.4,v37.1+12.4 | vlr:E756:w vtm:E7D8:c
6 v36.1+8.4,v37.1+12.4,@D=20.12;B=16.4,u32.4 | verll:E733:w vesl:E730:w vesra:E73A:w vesrl:E738:w vlm:E736:Wl vstm:E73E:s
6 v36.1+8.4,v37.1+12.4,u16.12,u32.4,u28.4 | vftci:E74A:wc
6 v36.1+8.4,v37.1+12.4,u16.16,u32.4 | vrep:E74D:w
6 v36.1+8.4,v37.1+12.4,u24.4 | vclzdp:E651:wc vcvbq:E64E:w vupkzh:E654:wc vupkzl:E65C:wc
6 v36.1+8.4,v37.1+12.4,u28.8,u16.8,u24.4 | vpsop:E65B:wc vsrp:E659:wc
6 v36.1+8.4,v37.1+12.4,u28.8,u24.4 | vcvdq:E64A:wc
6 v36.1+8.4,v37.1+12.4,u32.4 | vclz:E753:w vctz:E752:w vec:E7DB:c vecl:E7D9:c vgem:E754:w vlc:E7DE:w vlp:E7DF:w vpopct:E750:w vseg:E75F:w vuph:E7D7:w vupl:E7D6:w vuplh:E7D5:w vupll:E7D4:w
6 v36.1+8.4,v37.1+12.4,u32.4,u24.4 | vistr:E75C:wc
6 v36.1+8.4,v37.1+12.4,u32.4,u28.4 | vcfn:E65D:w vclfnh:E656:w vclfnl:E65E:w vcnf:E655:w vfsq:E7CE:w vlde:E7C4:w wfc:E7CB:c wfk:E7CA:c
6 v36.1+8.4,v37.1+12.4,u32.4,u28.4,u24.4 | vcdg:E7C3:w vcdlg:E7C1:w vcgd:E7C2:w vclgd:E7C0:w vfi:E7C7:w vfpso:E7CC:w vled:E7C5:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4 | vbperm:E785:w vcksm:E766:w vn:E768:w vnc:E769:w vnn:E76E:w vno:E76B:w vnx:E76C:w vo:E76A:w voc:E76F:w vscshp:E67C:w vsl:E774:w vslb:E775:w vsra:E77E:w vsrab:E77F:w vsrl:E77C:w vsrlb:E77D:w vx:E76D:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,u24.4 | vcsph:E67D:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,u24.8 | vsld:E786:w vsldb:E777:w vsrd:E787:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,u24.8,u32.4 | verim:E772:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,u28.8,u24.4 | vap:E671:wc vdp:E67A:wc vmp:E678:wc vmsp:E679:wc vpkzr:E670:wc vrp:E67B:wc vsdp:E67E:wc vsp:E673:wc vsrpr:E672:wc
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,u32.4 | va:E7F3:w vacc:E7F1:w vavg:E7F2:w vavgl:E7F0:w verllv:E773:w veslv:E770:w vesrav:E77A:w vesrlv:E778:w vgfm:E7B4:w vme:E7A6:w vmh:E7A3:w vml:E7A2:w vmle:E7A4:w vmlh:E7A1:w vmlo:E7A5:w vmn:E7FE:w vmnl:E7FC:w vmo:E7A7:w vmrh:E761:w vmrl:E760:w vmx:E7FF:w vmxl:E7FD:w vpdi:E784:w vpk:E794:w vs:E7F7:w vscbi:E7F5:w vsum:E764:w vsumg:E765:w vsumq:E767:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,u32.4,u24.4 | vceq:E7F8:wc vch:E7FB:wc vchl:E7F9:wc vfae:E782:wc vfee:E780:wc vfene:E781:wc vpkls:E795:wc vpks:E797:wc vschp:E674:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,u32.4,u28.4 | vcrnf:E675:w vd:E7B2:w vdl:E7B0:w vfa:E7E3:w vfd:E7E5:w vfm:E7E7:w vfs:E7E2:w vr:E7B3:w vrl:E7B1:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,u32.4,u28.4,u24.4 | vfce:E7E8:w vfch:E7EB:w vfche:E7EA:w vfmax:E7EF:w vfmin:E7EE:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,v39.1+32.4 | vperm:E78C:w vsel:E78D:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,v39.1+32.4,u20.4 | vac:E7BB:w vaccc:E7B9:w vblend:E789:w vgfma:E7BC:w vmae:E7AE:w vmah:E7AB:w vmal:E7AA:w vmale:E7AC:w vmalh:E7A9:w vmalo:E7AD:w vmao:E7AF:w vsbcbi:E7BD:w vsbi:E7BF:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,v39.1+32.4,u20.4,u24.4 | vmsl:E7B8:w vstrc:E78A:wc vstrs:E78B:wc
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,v39.1+32.4,u24.8 | veval:E788:w
6 v36.1+8.4,v37.1+12.4,v38.1+16.4,v39.1+32.4,u28.4,u20.4 | vfma:E78F:w vfms:E78E:w vfnma:E79F:w vfnms:E79E:w
6 v37.1+12.4,u20.16 | vtp:E65F:c
6 v37.1+12.4,v38.1+16.4,u20.16 | vtz:E67F:c
6 v37.1+12.4,v38.1+16.4,u24.4 | vcp:E677:c
6 v39.1+32.4,@D=20.12;B=16.4,u8.8 | vlrl:E635:wl vpkz:E634:wl vstrl:E63D:s vupkz:E63C:s
6 v39.1+32.4,r12.4,@D=20.12;B=16.4 | vlrlr:E637:wl vstrlr:E63F:s
"""

# What the book says and LLVM does not, or says otherwise because a compiler needs no more: z/Architecture Principles of Operation, the definitions
# and the characteristics in Appendix B. instructions.py lays it over the table.
KEEP: Final = """bal balr bas basr bassm bras brasl brct brctg brxh brxhg brxle brxlg
crj cgrj cij cgij clrj clgrj clij clgij"""  # the condition code stays
SET: Final = "iac mvcos ptf tre vfce vfch vfche"  # they set the condition code
STORAGE: Final = "efpc: lfpc:l pfd: pfdrl: sfpc: tabort: ptff:s"  # what they do with storage
LENGTHS: Final = """\
1 | cli cliy mvi mviy ni niy oi oiy stnsm stosm tm tmy xi xiy
2 | cghrl chhsi chrl clghrl clhhsi clhrl lghrl lhrl llghrl llhrl mvhhi sthrl
4 | alsi asi cal calgf cgfrl chsi clfhsi clgfrl clrl crl cs csy laa laal lan lao lax lgfrl llgfrl lpd lrl mvhi stcrw strl
8 | agsi algsi calg cds cdsy cghsi cgrl clghsi clgrl csg cvby cvdy laag laalg lang laog laxg lgrl lpdg mvghi stgrl strag tpi
16 | cdsg cvbg cvdg vlbr vler vlrl vlrlr vpkz vstbr vster vstl vstrl vstrlr vupkz
24 | lgsc stgsc
52 | msch stsch
96 | tsch
256 | tbegin tbeginc
4096 | stsi"""  # bytes of the storage operand
