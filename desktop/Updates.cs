using System;
using System.IO;
using System.Net;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;

internal sealed class Release {
    public string repository { get; set; }
    public int sequence { get; set; }
    public string version { get; set; }
    public string asset { get; set; }
    public long bytes { get; set; }
    public string sha256 { get; set; }
}

internal sealed class Channel {
    public string repository { get; set; }
    public int sequence { get; set; }
    public string version { get; set; }
    public string publicKey { get; set; }

    const string Asset = "PaxomCore-Setup.exe";
    const string Manifest = "paxomcore-update.json";
    const string Signature = "paxomcore-update.sig";
    internal delegate void Download(Uri address, Stream output, long limit);

    internal static string TextResource(string name) {
        using(var stream=Assembly.GetExecutingAssembly().GetManifestResourceStream(name))
        using(var reader=new StreamReader(stream,Encoding.UTF8)) return reader.ReadToEnd();
    }

    internal static Channel Load() {
        var obj=new JavaScriptSerializer().Deserialize<Channel>(TextResource("channel"));
        if(obj==null || !Regex.IsMatch(obj.repository??"", @"\A[A-Za-z0-9-]{1,39}/[a-zA-Z0-9_.-]{1,100}\z") ||
           !ValidVersion(obj.version) || obj.sequence<1 || String.IsNullOrEmpty(obj.publicKey))
            throw new InvalidDataException("Не настроен канал обновлений.");
        return obj;
    }

    static bool ValidVersion(string v) {
        Version parsed;
        return Regex.IsMatch(v??"", @"\A(?:0|[1-9]\d{0,4})(?:\.(?:0|[1-9]\d{0,4})){2}\z") &&
               Version.TryParse(v,out parsed) && parsed.ToString(3)==v &&
               parsed.Major<65535 && parsed.Minor<65535 && parsed.Build<65535;
    }

    internal Release Verify(byte[] body,byte[] signature) {
        if(body.Length>4096 || signature.Length!=384)
            throw new InvalidDataException("Неверный размер описания или подписи.");
        using(var rsa=new RSACryptoServiceProvider()) {
            rsa.PersistKeyInCsp=false;
            rsa.FromXmlString(publicKey);
            if(rsa.KeySize!=3072 || !rsa.VerifyData(body,CryptoConfig.MapNameToOID("SHA256"),signature))
                throw new InvalidDataException("Подпись обновления не совпала.");
        }
        var r=new JavaScriptSerializer().Deserialize<Release>(new UTF8Encoding(false,true).GetString(body));
        if(r==null || r.repository!=repository || r.asset!=Asset || !ValidVersion(r.version) ||
           r.sequence<1 || r.bytes<1 || r.bytes>300L*1024*1024 ||
           !Regex.IsMatch(r.sha256??"", @"\A[0-9a-f]{64}\z"))
            throw new InvalidDataException("Некорректное описание обновления.");
        if(r.sequence==sequence && r.version==version) return null;
        if(r.sequence<=sequence || new Version(r.version)<=new Version(version))
            throw new InvalidDataException("Канал предлагает старую или конфликтующую версию.");
        return r;
    }

    Uri AssetUri(string name,string tag="latest") {
        string path=tag=="latest" ? "latest/download/" : "download/v"+tag+"/";
        return new Uri("https://github.com/"+repository+"/releases/"+path+name+"?check="+DateTime.UtcNow.Ticks);
    }

    internal Release Latest(Download download) {
        using(var body=new MemoryStream())
        using(var sig=new MemoryStream()) {
            download(AssetUri(Manifest),body,4096);
            download(AssetUri(Signature),sig,384);
            return Verify(body.ToArray(),sig.ToArray());
        }
    }

    // Caller must use a fresh path. Keep the file locked between verification and Process.Start.
    internal void Fetch(Release r,string file,Download download,Action<string> launch) {
        bool created=false, launched=false;
        try {
            using(var output=new FileStream(file,FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
                created=true;
                download(AssetUri(Asset,r.version),output,r.bytes);
            }
            using(var input=new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.Read))
            using(var sha=SHA256.Create()) {
                var hash=BitConverter.ToString(sha.ComputeHash(input)).Replace("-","").ToLowerInvariant();
                if(input.Length!=r.bytes || hash!=r.sha256)
                    throw new InvalidDataException("Размер или SHA-256 установщика не совпал.");
                launch(file);
                launched=true;
            }
        } finally {
            if(created && !launched) File.Delete(file);
        }
    }

    internal static void ValidateAddress(Uri uri) {
        if(!uri.IsAbsoluteUri || uri.Scheme!="https" || !uri.IsDefaultPort || uri.UserInfo.Length!=0 ||
            (uri.Host!="github.com" && uri.Host!="release-assets.githubusercontent.com" &&
             uri.Host!="objects.githubusercontent.com"))
            throw new InvalidDataException("Ссылка ведёт за пределы GitHub.");
    }

    internal static void ReadRemote(Uri uri,Stream output,long limit) {
        ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
        var watch=System.Diagnostics.Stopwatch.StartNew();
        for(int hop=0;hop<5;hop++) {
            ValidateAddress(uri);
            var request=(HttpWebRequest)WebRequest.Create(uri);
            request.UserAgent="PaxomCore-Desktop";
            request.AllowAutoRedirect=false;
            request.Timeout=12000;
            request.ReadWriteTimeout=15000;
            request.CachePolicy=new System.Net.Cache.RequestCachePolicy(System.Net.Cache.RequestCacheLevel.NoCacheNoStore);
            using(var response=(HttpWebResponse)request.GetResponse()) {
                int status=(int)response.StatusCode;
                if(status==301 || status==302 || status==303 || status==307 || status==308) {
                    var location=response.Headers[HttpResponseHeader.Location];
                    if(String.IsNullOrWhiteSpace(location)) throw new InvalidDataException("Пустая ссылка на обновление.");
                    uri=new Uri(uri,location);
                    continue;
                }
                if(status!=200 || response.ContentLength>limit) throw new InvalidDataException("Неверный ответ GitHub.");
                using(var stream=response.GetResponseStream()) {
                    var buffer=new byte[65536];
                    long total=0;
                    int read;
                    while((read=stream.Read(buffer,0,buffer.Length))>0) {
                        total+=read;
                        if(total>limit || watch.Elapsed.TotalSeconds>(limit>4096 ? 300 : 30))
                            throw new InvalidDataException("Превышен лимит загрузки.");
                        output.Write(buffer,0,read);
                    }
                }
                return;
            }
        }
        throw new InvalidDataException("Слишком много перенаправлений.");
    }
}
