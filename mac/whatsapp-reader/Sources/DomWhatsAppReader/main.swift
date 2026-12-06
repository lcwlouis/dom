// The program that holds Full Disk Access. It takes no arguments, prints nothing and answers one request.
import Darwin
import WhatsAppReader

guard let paths = Paths.forUser() else { exit(1) }
exit(Reader.run(paths: paths))
