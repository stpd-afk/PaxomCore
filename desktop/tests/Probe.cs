using System;
using System.Text;
using System.Security.Cryptography;
using System.IO;
using System.Web.Script.Serialization;


internal static class Probe {
 static int okCount;
 static readonly UTF8Encoding utf8 = new UTF8Encoding(false);
 static readonly JavaScriptSerializer json = new JavaScriptSerializer();
 static void Assert(bool flag,string name) {if(!flag) throw new Exception("Failed "+name);okCount++;Console.WriteLine("PASS "+name);}
 static void Rejected(Action task,string name) {
  try {task();}catch(InvalidDataException){Assert(true,name);return;}
  throw new Exception("Unexpected pass "+name);
 }
 public static void Main() {
  var channel=Channel.Load(); var sample=utf8.GetBytes("local synthetic dry run");
  var file=Path.Combine(Environment.CurrentDirectory,"fixture.bin");
  if(File.Exists(file) || Directory.Exists(Path.Combine(Environment.CurrentDirectory,"fixture-install")))
    throw new IOException("Run in a fresh temporary directory.");
  using(var rsa=new RSACryptoServiceProvider(3072)){
   rsa.PersistKeyInCsp=false;
   var info=new Release{repository=channel.repository,asset="PaxomCore-Setup.exe",version="1.1.0",sequence=2,bytes=sample.Length};
   using(var sha=SHA256.Create())info.sha256=BitConverter.ToString(sha.ComputeHash(sample)).Replace("-","").ToLowerInvariant();
   byte[] manifest=null,signature=null;
   Action encode=()=>{manifest=utf8.GetBytes(json.Serialize(info));signature=rsa.SignData(manifest,CryptoConfig.MapNameToOID("SHA256"));};
   encode();
   Rejected(()=>channel.Verify(manifest,signature),"real channel rejects independent signer");
   channel.publicKey=rsa.ToXmlString(false);
   channel.version="1.0.0";channel.sequence=1;
   Assert(channel.Verify(manifest,signature).version=="1.1.0","small signed update");
   info.sequence=1;info.version="1.0.0";encode();
   Assert(channel.Verify(manifest,signature)==null,"same version not offered");
   info.sequence=0;info.version="0.9.0";encode();Rejected(()=>channel.Verify(manifest,signature),"negative or zero sequence");
   info.sequence=2;info.version="1.0.0";encode();Rejected(()=>channel.Verify(manifest,signature),"same version but changed sequence");
   info.version="0.9.0";encode();Rejected(()=>channel.Verify(manifest,signature),"declining version");
   info.version="1.1.0";info.repository="example/stub";encode();Rejected(()=>channel.Verify(manifest,signature),"wrong project");
   info.repository=channel.repository;info.asset="Other.exe";encode();Rejected(()=>channel.Verify(manifest,signature),"wrong asset");
   info.asset="PaxomCore-Setup.exe";encode();
   var touched= (byte[])manifest.Clone(); touched[touched.Length-1]^=1;
   Rejected(()=>channel.Verify(touched,signature),"altered bytes");
   Rejected(()=>channel.Verify(manifest,new byte[0]),"absent signature");
   var next = channel.Latest((addr,output,limit)=>{
     Channel.ValidateAddress(addr);
     Assert(addr.AbsolutePath.StartsWith("/"+channel.repository+"/releases/latest/download/"),"latest download host+path");
     byte[] bytes=addr.AbsolutePath.EndsWith(".json") ? manifest : signature;
     output.Write(bytes,0,bytes.Length);
   });
   bool invoked=false;
   Rejected(()=>channel.Fetch(next,file,(u,s,l)=>s.Write(sample,0,sample.Length-1),path=>invoked=true),"incomplete payload");
   Assert(!invoked&&!File.Exists(file),"incomplete binary removed without launch");
   var bad=(byte[])sample.Clone();bad[0]^=1;
   Rejected(()=>channel.Fetch(next,file,(u,s,l)=>s.Write(bad,0,bad.Length),path=>invoked=true),"bad hash");
   Assert(!invoked&&!File.Exists(file),"corrupt binary removed without launch");
   channel.Fetch(next,file,(u,s,l)=>{Channel.ValidateAddress(u);Assert(u.AbsolutePath.EndsWith("/v1.1.0/PaxomCore-Setup.exe"),"tagged release path");s.Write(sample,0,sample.Length);},path=>invoked=File.Exists(path));
   Assert(invoked,"successful delivery (synthetic delegate only)");
   Rejected(()=>Channel.ValidateAddress(new Uri("http://github.com/")),"no HTTP redirects");
   Rejected(()=>Channel.ValidateAddress(new Uri("https://example.org/")),"no external redirect");
   Rejected(()=>Channel.ValidateAddress(new Uri("https://github.com:444/")),"no unusual HTTPS port");
   Rejected(()=>Channel.ValidateAddress(new Uri("https://u@github.com/")),"no userinfo");
   Rejected(()=>Channel.ValidateAddress(new Uri("https://github.com.example.org/")),"no look-alike host");
   Channel.ValidateAddress(new Uri("https://release-assets.githubusercontent.com/"));
   Assert(true,"GitHub asset host allowed");
  }
  string root=Path.Combine(Environment.CurrentDirectory,"fixture-install");
  string app=Path.Combine(root,"App"),stage=Path.Combine(root,"stage"),data=Path.Combine(root,"Data");
  Rejected(()=>Installation.SafePath(root,"../malicious"),"reject extraction outside root");
  Rejected(()=>Installation.SafePath(root,"good.exe:stream"),"reject alternate stream");
  foreach(var dir in new[]{stage,data})Directory.CreateDirectory(dir);
  File.WriteAllText(Path.Combine(stage,"PaxomCore.exe"), "bootstrap");
  Installation.Switch(root,stage,file,()=>{});
  Assert(File.ReadAllText(Path.Combine(app,"PaxomCore.exe"))=="bootstrap","initial install under empty root");
  Directory.CreateDirectory(stage);
  string origExe=Path.Combine(app,"PaxomCore.exe"),upgraded=Path.Combine(stage,"PaxomCore.exe"),db=Path.Combine(data,"leads.db"),config=Path.Combine(data,"config.yaml"),origSetup=Path.Combine(root,"Setup.exe");
  File.WriteAllText(origExe,"original");File.WriteAllText(origSetup,"origSetup");File.WriteAllText(upgraded,"next");File.WriteAllText(db,"synthetic db marker");File.WriteAllText(config,"synthetic config");
  Rejected(()=>Installation.Switch(root,stage,file,()=>{throw new InvalidDataException("deliberately failed registration");}),"installation registration error");
  Assert(File.ReadAllText(origExe)=="original"&&File.ReadAllText(origSetup)=="origSetup","restore application and installer");
  Assert(File.ReadAllText(db)=="synthetic db marker"&&File.ReadAllText(config)=="synthetic config","data preserved in rollback");
  Installation.Switch(root,stage,file,()=>{});
  Assert(File.ReadAllText(origExe)=="next"&&File.ReadAllText(origSetup)==utf8.GetString(sample),"accepted staging");
  Assert(File.ReadAllText(db)=="synthetic db marker"&&File.ReadAllText(config)=="synthetic config","data preserved after success");
  Assert(Directory.GetDirectories(root,"previous-*").Length>=1,"previous copy retained");
  Console.WriteLine("{0} checks OK",okCount);
 }
}
